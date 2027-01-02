#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""大盘拥挤度风险观测指标：低频抓取全A股/深市/创业板拥挤度及八只宽基指数，幂等维护快照。

设计要点（相对原单文件 congestion_chart.py 的健壮性加固）
----------------------------------------------------------------------
1. 三市场独立拥挤度：同步抓取乐咕乐股三条独立口径：
   - ashares  (ashares-congestion)  全A股大盘拥挤度（基准：上证指数 000001.SH）
   - szshares (szshares-congestion) 深市拥挤度（基准：深证成指 399001.SZ）
   - cyshares (cyshares-congestion) 创业板拥挤度（基准：创业板指 399006.SZ）
2. 交易日历骨架与自愈回填：
   - 乐咕非 VIP 接口会隐藏最近约 50 个交易日的数值（但保留日期骨架），网页表格提供最近约 30 个交易日，
     首次抓取中间存在约 20 个交易日缺口。
   - 本模块将隐藏日期显式保留为空值骨架行（绝不跨缺口伪造均线或连线）；每次运行按“只进不出”原则
     合并历史快照，随着接口窗口逐日推进，早期缺口自动回填，此后因每日增量持久化永不产生新缺口。
3. 抗改版与严格校验：
   - 动态解析网页表格表头定位列索引，并对 top5_yi / total_yi * 100 与拥挤度做交叉核验（误差 <= 0.5pp）；
   - API 成交额（千元）统一换算为亿元；小数/百分比混合自动归一化并严格校验 (0, 100] 区间与非未来日期。
4. 网络防护与安全语义：
   - 使用北京时间（Asia/Shanghai）生成 token 并做日期偏移容错 (0, -1, 1)；
   - 401/403/429 限流立即停止不重试，仅对网络抖动/5xx 做有限退避重试；守护线程硬超时防 CI 挂死；
   - 指数行情三路回退（腾讯分页主力 → 新浪备选 → 东方财富兜底）且支持按本地末日增量拉取；
   - 所有写入均采用临时文件 + os.replace 原子替换；全部源失败时不破坏既有快照。
"""
from __future__ import annotations

import argparse
import csv
from datetime import date, datetime, timedelta
import functools
import hashlib
from html import unescape as html_unescape
import json
import logging
import math
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import Any
from urllib import parse as urlparse
from zoneinfo import ZoneInfo

import requests

LOG = logging.getLogger("congestion-fetch")
BJ = ZoneInfo("Asia/Shanghai")
ROOT = Path(__file__).resolve().parent

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

LEGU_BASE = "https://legulegu.com"

MARKETS: dict[str, dict[str, str]] = {
    "ashares": {
        "slug": "ashares-congestion",
        "name": "全A股（大盘拥挤度）",
        "short_name": "全A股",
        "benchmark_code": "000001.SH",
        "benchmark_name": "上证指数",
        "desc": "全部A股成交额排名前5%个股成交额 ÷ 全部A股总成交额",
    },
    "szshares": {
        "slug": "szshares-congestion",
        "name": "深市拥挤度",
        "short_name": "深市",
        "benchmark_code": "399001.SZ",
        "benchmark_name": "深证成指",
        "desc": "深市成交额排名前5%个股成交额 ÷ 深市总成交额",
    },
    "cyshares": {
        "slug": "cyshares-congestion",
        "name": "创业板拥挤度",
        "short_name": "创业板",
        "benchmark_code": "399006.SZ",
        "benchmark_name": "创业板指",
        "desc": "创业板成交额排名前5%个股成交额 ÷ 创业板总成交额",
    },
}
MARKET_KEYS: tuple[str, ...] = tuple(MARKETS.keys())
MARKET_FIELDS: tuple[str, ...] = ("close", "top5_yi", "total_yi", "pct")

SNAPSHOT_COLS: list[str] = ["date"] + [
    f"{m}_{f}" for m in MARKET_KEYS for f in MARKET_FIELDS
]

# 8 只预设对照宽基指数：(标准代码, 显示名, 东财 secid, 腾讯/新浪代码)
INDEX_PRESETS: tuple[tuple[str, str, str, str], ...] = (
    ("000001.SH", "上证指数", "1.000001", "sh000001"),
    ("399001.SZ", "深证成指", "0.399001", "sz399001"),
    ("399006.SZ", "创业板指", "0.399006", "sz399006"),
    ("000300.SH", "沪深300", "1.000300", "sh000300"),
    ("000905.SH", "中证500", "1.000905", "sh000905"),
    ("000852.SH", "中证1000", "1.000852", "sh000852"),
    ("000016.SH", "上证50", "1.000016", "sh000016"),
    ("000688.SH", "科创50", "1.000688", "sh000688"),
)
INDEX_CODES: tuple[str, ...] = tuple(item[0] for item in INDEX_PRESETS)
INDEX_META: dict[str, dict[str, str]] = {
    code: {"code": code, "name": name, "secid": secid, "tcode": tcode}
    for code, name, secid, tcode in INDEX_PRESETS
}
INDEX_COLS: list[str] = ["date", *INDEX_CODES]

CROSS_CHECK_TOL_PP = 0.50  # 成交额比值与拥挤度最大允许偏差（百分点）
TENCENT_CHUNK = 800
INCREMENTAL_OVERLAP_DAYS = 20  # 增量拉取指数时向前回溯校验的日历天数
HISTORY_START = date(2011, 9, 1)


class RateLimitError(RuntimeError):
    """上游返回 401/403/429 时立即抛出，禁止重试绕过。"""


def _hard_timeout(seconds: float):
    """守护线程硬超时装饰器：防止网络请求无限挂起阻塞 CI。"""

    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            box: dict[str, Any] = {}

            def work():
                try:
                    box["v"] = fn(*args, **kwargs)
                except BaseException as exc:  # noqa: BLE001
                    box["e"] = exc

            thread = threading.Thread(target=work, daemon=True)
            thread.start()
            thread.join(seconds)
            if thread.is_alive():
                raise TimeoutError(f"{fn.__name__} 超过 {seconds:.0f}s 未返回（网络挂起），放弃")
            if "e" in box:
                raise box["e"]
            return box["v"]

        return wrapper

    return deco


# ---------------------------------------------------------------------------
# 纯函数：解析、归一化、校验与原子 I/O（可完全离线单测）
# ---------------------------------------------------------------------------

def bj_today(now: datetime | None = None) -> date:
    """返回北京时间日期。"""
    return (now.astimezone(BJ) if now else datetime.now(BJ)).date()


def legu_token(day: date) -> str:
    """乐咕接口 token = MD5(YYYY-MM-DD)。"""
    return hashlib.md5(day.isoformat().encode("utf-8")).hexdigest()


def parse_date_str(raw: object) -> str | None:
    """统一日期为 'YYYY-MM-DD'，支持 ISO、YYYYMMDD、秒/毫秒时间戳。"""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if m:
        try:
            d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            return d.isoformat()
        except ValueError:
            return None
    if re.fullmatch(r"\d{8}", s):
        try:
            d = date(int(s[:4]), int(s[4:6]), int(s[6:8]))
            return d.isoformat()
        except ValueError:
            return None
    if s.isdigit():
        n = int(s)
        if n > 10**12:
            n //= 1000
        try:
            return datetime.fromtimestamp(n, tz=BJ).date().isoformat()
        except (OSError, OverflowError, ValueError):
            return None
    return None


def to_float(raw: object) -> float | None:
    """解析数值（兼容千分位、百分号、空格）；非有限数或非法值返回 None。"""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if math.isfinite(val) else None
    s = str(raw).strip().replace(",", "").replace("%", "").replace(" ", "")
    if not s or s.lower() in ("nan", "null", "none", "-", "--", "inf", "-inf"):
        return None
    try:
        val = float(s)
    except ValueError:
        return None
    return val if math.isfinite(val) else None


def normalize_pct(value: float) -> float:
    """将小数(如 0.4321)或百分比(如 43.21)统一为百分比，并校验 (0, 100]。"""
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"拥挤度必须为有限正数：{value}")
    pct = value * 100.0 if value <= 1.5 else value
    if not (0.0 < pct <= 100.0):
        raise ValueError(f"拥挤度超出 (0, 100] 合法区间：{pct}")
    return pct


def extract_csrf(html: str) -> tuple[str | None, str]:
    """从页面 HTML 提取 _csrf 值与请求头名称（不依赖 meta 属性顺序）。"""
    csrf_val: str | None = None
    header_name = "X-CSRF-TOKEN"
    for tag in re.findall(r"<meta\b[^>]*>", html, flags=re.IGNORECASE):
        name_m = re.search(r"""\bname\s*=\s*['"]([^'"]+)['"]""", tag, flags=re.IGNORECASE)
        content_m = re.search(r"""\bcontent\s*=\s*['"]([^'"]+)['"]""", tag, flags=re.IGNORECASE)
        if not name_m or not content_m:
            continue
        meta_name = name_m.group(1).strip()
        meta_val = html_unescape(content_m.group(1).strip())
        if meta_name == "_csrf" and meta_val:
            csrf_val = meta_val
        elif meta_name == "_csrf_header" and meta_val:
            header_name = meta_val
    return csrf_val, header_name


def validate_record(
    day: str,
    close: float | None,
    top5_yi: float | None,
    total_yi: float | None,
    pct_raw: float | None,
    *,
    today: date,
) -> dict[str, float | None]:
    """校验单日拥挤度记录；任一关键字段异常即抛 ValueError。"""
    parsed_day = parse_date_str(day)
    if not parsed_day:
        raise ValueError(f"无效交易日期：{day!r}")
    if parsed_day > today.isoformat():
        raise ValueError(f"拒绝未来日期：{parsed_day} > {today.isoformat()}")
    if close is None or not math.isfinite(close) or close <= 0:
        raise ValueError(f"{parsed_day} 收盘价非法：{close!r}")
    if pct_raw is None:
        raise ValueError(f"{parsed_day} 缺少拥挤度数值")
    pct = normalize_pct(pct_raw)

    if top5_yi is not None and (not math.isfinite(top5_yi) or top5_yi <= 0):
        raise ValueError(f"{parsed_day} 前5%成交额非法：{top5_yi!r}")
    if total_yi is not None and (not math.isfinite(total_yi) or total_yi <= 0):
        raise ValueError(f"{parsed_day} 总成交额非法：{total_yi!r}")
    if top5_yi is not None and total_yi is not None:
        if top5_yi > total_yi * 1.005:
            raise ValueError(f"{parsed_day} 前5%成交额({top5_yi})大于总成交额({total_yi})")
        calc_pct = top5_yi / total_yi * 100.0
        if abs(calc_pct - pct) > CROSS_CHECK_TOL_PP:
            raise ValueError(
                f"{parsed_day} 成交额比值({calc_pct:.2f}%)与拥挤度({pct:.2f}%)偏差超过 {CROSS_CHECK_TOL_PP}pp"
            )
    return {
        "close": round(float(close), 4),
        "top5_yi": round(float(top5_yi), 4) if top5_yi is not None else None,
        "total_yi": round(float(total_yi), 4) if total_yi is not None else None,
        "pct": round(float(pct), 4),
    }


def _extract_amount_yi(item: dict[str, Any], yi_key: str, raw_key: str) -> float | None:
    """提取成交额（亿元）：优先使用接口已换算的 *Yi 字段，否则由千元除以 1e5。
    若接口返回非正值（<=0），原样传给 validate_record 显性拒绝，不静默转 None 绕过交叉校验。
    """
    val_yi = to_float(item.get(yi_key))
    if val_yi is not None:
        return val_yi
    val_raw = to_float(item.get(raw_key))
    if val_raw is not None:
        return val_raw / 1e5
    return None


def parse_api_items(
    items: list[dict[str, Any]],
    *,
    today: date,
) -> tuple[dict[str, dict[str, float | None]], set[str]]:
    """解析乐咕 JSON items，返回 (有效记录字典, 全量交易日历骨架集合)。

    非 VIP 隐藏日期仅有 {"date": "YYYY-MM-DD"}，会被收入 calendar_dates 以便显式标记缺口。
    """
    valid: dict[str, dict[str, float | None]] = {}
    calendar_dates: set[str] = set()
    dropped = 0

    for item in items:
        if not isinstance(item, dict):
            dropped += 1
            continue
        day = parse_date_str(item.get("date"))
        if not day:
            dropped += 1
            continue
        if day > today.isoformat():
            LOG.warning("忽略 API 未来日期记录：%s", day)
            continue
        calendar_dates.add(day)

        raw_pct = item.get("congestionPercent")
        if raw_pct is None:
            raw_pct = item.get("congestion")
        pct_val = to_float(raw_pct)
        close_val = to_float(item.get("close"))
        if pct_val is None and close_val is None:
            # 乐咕非 VIP 隐藏尾部行：仅保留日期骨架，不计作错误丢弃
            continue
        top5_yi = _extract_amount_yi(item, "top5AmountYi", "top5Amount")
        total_yi = _extract_amount_yi(item, "totalAmountYi", "totalAmount")
        try:
            rec = validate_record(day, close_val, top5_yi, total_yi, pct_val, today=today)
        except ValueError as exc:
            dropped += 1
            LOG.warning("丢弃 API 异常记录：%s", exc)
            continue

        if day in valid:
            prev = valid[day]
            if abs(float(prev["pct"]) - float(rec["pct"])) > 0.05 or abs(float(prev["close"]) - float(rec["close"])) > 0.05:
                raise ValueError(f"API 返回同一日期 {day} 的冲突记录：{prev} vs {rec}")
            continue
        valid[day] = rec

    if dropped:
        LOG.warning("API 共丢弃 %d 条无法解析/异常记录", dropped)
    return valid, calendar_dates


def _locate_table_columns(header_cells: list[str]) -> dict[str, int] | None:
    """根据表头关键字动态定位各列索引，降低网页改版风险。"""
    cols: dict[str, int] = {}
    for idx, raw in enumerate(header_cells):
        text = raw.replace(" ", "")
        if "日期" in text and "date" not in cols:
            cols["date"] = idx
        elif "收盘" in text and "close" not in cols:
            cols["close"] = idx
        elif ("前5%" in text or "前5％" in text) and "top5_yi" not in cols:
            cols["top5_yi"] = idx
        elif "拥挤度" in text and "pct" not in cols:
            cols["pct"] = idx
        elif "成交额" in text and "total_yi" not in cols:
            cols["total_yi"] = idx
    if "date" in cols and "close" in cols and "pct" in cols:
        return cols
    return None


def parse_html_table(html: str, *, today: date) -> dict[str, dict[str, float | None]]:
    """从乐咕网页 HTML 表格中解析最近约 30 个交易日数据（动态表头 + 交叉校验）。"""
    if not html:
        return {}
    col_map: dict[str, int] | None = None
    out: dict[str, dict[str, float | None]] = {}

    for tr in re.findall(r"<tr\b[^>]*>(.*?)</tr>", html, flags=re.S | re.I):
        raw_cells = re.findall(r"<t[dh]\b[^>]*>(.*?)</t[dh]>", tr, flags=re.S | re.I)
        cells = [html_unescape(re.sub(r"<[^>]+>", "", c)).strip() for c in raw_cells]
        if len(cells) < 3:
            continue

        detected = _locate_table_columns(cells)
        if detected is not None:
            col_map = detected
            continue

        cmap = col_map or {"date": 0, "close": 1, "top5_yi": 2, "total_yi": 3, "pct": 4}
        max_req = max(cmap["date"], cmap["close"], cmap["pct"])
        if len(cells) <= max_req:
            continue
        day = parse_date_str(cells[cmap["date"]])
        if not day or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", cells[cmap["date"]]):
            continue

        close_val = to_float(cells[cmap["close"]])
        pct_val = to_float(cells[cmap["pct"]])
        top5_idx = cmap.get("top5_yi")
        tot_idx = cmap.get("total_yi")
        top5_val = to_float(cells[top5_idx]) if top5_idx is not None and top5_idx < len(cells) else None
        tot_val = to_float(cells[tot_idx]) if tot_idx is not None and tot_idx < len(cells) else None
        try:
            rec = validate_record(day, close_val, top5_val, tot_val, pct_val, today=today)
        except ValueError as exc:
            LOG.warning("丢弃网页表格异常行（%s）：%s", day, exc)
            continue
        out[day] = rec

    return out


def merge_market_series(
    existing: dict[str, dict[str, float | None] | None],
    api_valid: dict[str, dict[str, float | None]],
    html_recent: dict[str, dict[str, float | None]],
    calendar_dates: set[str],
) -> tuple[dict[str, dict[str, float | None] | None], dict[str, int]]:
    """按“只进不出 + 自动回填 + 保留缺口骨架”合并单个市场序列。"""
    merged: dict[str, dict[str, float | None] | None] = {
        d: (dict(v) if v is not None else None) for d, v in existing.items()
    }
    before_valid = sum(1 for v in merged.values() if v is not None)
    before_gaps = {d for d, v in merged.items() if v is None}

    # 1. 确保所有交易日历骨架存在（缺失日显式为 None，不伪造连续）
    for d in calendar_dates:
        merged.setdefault(d, None)

    backfilled = 0

    def _upsert(day: str, rec: dict[str, float | None], *, prefer_over_existing: bool) -> None:
        nonlocal backfilled
        old = merged.get(day)
        if old is None:
            if day in before_gaps:
                backfilled += 1
            merged[day] = dict(rec)
            return
        # 已有有效记录：核对偏差，仅在允许覆盖（例如 API 更高精度覆盖网页两位小数）时更新
        if abs(float(old["pct"]) - float(rec["pct"])) > 1.0:
            LOG.warning(
                "日期 %s 新旧拥挤度差异较大：旧=%.4f%% 新=%.4f%%（按优先级保留）",
                day, float(old["pct"]), float(rec["pct"]),
            )
        if prefer_over_existing:
            updated = dict(old)
            for k in MARKET_FIELDS:
                if rec.get(k) is not None:
                    updated[k] = rec[k]
            merged[day] = updated

    # 2. 先合入 API（4 位小数精度，且会自动填补此前被隐藏的缺口日）
    for d, rec in api_valid.items():
        _upsert(d, rec, prefer_over_existing=True)

    # 3. 再合入网页表格（仅填补缺失/缺口日，绝不以 2 位小数降级覆盖已有 4 位小数 API 快照）
    for d, rec in html_recent.items():
        _upsert(d, rec, prefer_over_existing=False)

    after_valid = sum(1 for v in merged.values() if v is not None)
    remaining_gaps = sum(1 for v in merged.values() if v is None)
    return merged, {
        "before_valid": before_valid,
        "after_valid": after_valid,
        "added_valid": after_valid - before_valid,
        "backfilled_gaps": backfilled,
        "remaining_gaps": remaining_gaps,
    }


def _fmt_num(val: float | None) -> str:
    return "" if val is None else f"{val:.4f}"


def read_snapshot(path: Path) -> dict[str, dict[str, dict[str, float | None] | None]]:
    """读取 congestion/snapshot.csv → {market: {date: rec_or_None}}。"""
    data: dict[str, dict[str, dict[str, float | None] | None]] = {m: {} for m in MARKET_KEYS}
    if not path.exists():
        return data
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if list(reader.fieldnames or ()) != SNAPSHOT_COLS:
            raise ValueError(f"快照列名不符：{reader.fieldnames} != {SNAPSHOT_COLS}")
        for raw in reader:
            day = parse_date_str(raw.get("date"))
            if not day:
                continue
            for m in MARKET_KEYS:
                pct = to_float(raw.get(f"{m}_pct"))
                close = to_float(raw.get(f"{m}_close"))
                top5 = to_float(raw.get(f"{m}_top5_yi"))
                total = to_float(raw.get(f"{m}_total_yi"))
                if pct is not None and close is not None:
                    data[m][day] = {
                        "close": close,
                        "top5_yi": top5,
                        "total_yi": total,
                        "pct": pct,
                    }
                else:
                    # 保留骨架日期（若任意市场当日存在记录或空骨架行）
                    data[m][day] = None
    return data


def atomic_write_csv(path: Path, fieldnames: list[str], rows: list[dict[str, str]]) -> None:
    """原子写入 CSV（临时文件 + os.replace），防止中断损坏快照。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="congestion-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames, lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def write_snapshot(
    path: Path,
    market_data: dict[str, dict[str, dict[str, float | None] | None]],
) -> int:
    """把三市场合并结果按日期升序原子写回 snapshot.csv。"""
    all_dates = sorted({d for series in market_data.values() for d in series})
    rows: list[dict[str, str]] = []
    for d in all_dates:
        row: dict[str, str] = {"date": d}
        for m in MARKET_KEYS:
            rec = market_data.get(m, {}).get(d)
            for field in MARKET_FIELDS:
                row[f"{m}_{field}"] = _fmt_num(rec.get(field) if rec else None)
        rows.append(row)
    atomic_write_csv(path, SNAPSHOT_COLS, rows)
    return len(rows)


def read_index_snapshot(path: Path) -> dict[str, dict[str, float]]:
    """读取多指数快照 CSV → {code: {date: close}}。"""
    data: dict[str, dict[str, float]] = {code: {} for code in INDEX_CODES}
    if not path.exists():
        return data
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if list(reader.fieldnames or ()) != INDEX_COLS:
            raise ValueError(f"指数快照列名不符：{reader.fieldnames} != {INDEX_COLS}")
        for raw in reader:
            day = parse_date_str(raw.get("date"))
            if not day:
                continue
            for code in INDEX_CODES:
                val = to_float(raw.get(code))
                if val is not None and val > 0:
                    data[code][day] = val
    return data


def write_index_snapshot(path: Path, index_data: dict[str, dict[str, float]]) -> int:
    """将 8 只预设指数收盘价按日期升序原子写回 index_snapshot.csv。"""
    all_dates = sorted({d for series in index_data.values() for d in series})
    rows: list[dict[str, str]] = []
    for d in all_dates:
        row: dict[str, str] = {"date": d}
        for code in INDEX_CODES:
            val = index_data.get(code, {}).get(d)
            row[code] = "" if val is None else f"{val:.4f}"
        rows.append(row)
    atomic_write_csv(path, INDEX_COLS, rows)
    return len(rows)


def import_local_csv(
    snapshot_path: Path,
    csv_path: Path,
    market: str,
    *,
    today: date | None = None,
) -> dict[str, int]:
    """将本地历史 CSV（如旧版 congestion_cache.csv）校验后合并回填至指定市场。"""
    if market not in MARKETS:
        raise ValueError(f"未知市场：{market}，可选 {MARKET_KEYS}")
    today = today or bj_today()
    imported: dict[str, dict[str, float | None]] = {}
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            raise ValueError(f"导入文件为空或无表头：{csv_path}")
        fields = [c.strip() for c in reader.fieldnames]
        for raw in reader:
            norm = {k.strip(): (v or "").strip() for k, v in raw.items() if k is not None}
            day = parse_date_str(norm.get("date") or norm.get("日期"))
            if not day:
                continue
            close = to_float(
                norm.get("close") or norm.get("legu_close(上证指数)") or norm.get("收盘价")
            )
            pct = to_float(norm.get("congestion") or norm.get("pct") or norm.get("拥挤度(%)"))
            top5 = to_float(norm.get("top5_yi") or norm.get("top5"))
            total = to_float(norm.get("total_yi") or norm.get("total"))
            if close is None or pct is None:
                continue
            imported[day] = validate_record(day, close, top5, total, pct, today=today)
    if not imported:
        raise ValueError(f"未在 {csv_path} 解析到有效记录（表头：{fields}）")

    market_data = read_snapshot(snapshot_path)
    merged, stats = merge_market_series(
        market_data[market],
        api_valid=imported,
        html_recent={},
        calendar_dates=set(imported.keys()),
    )
    market_data[market] = merged
    write_snapshot(snapshot_path, market_data)
    return stats


# ---------------------------------------------------------------------------
# 网络层：乐咕乐股（会话 + CSRF + token）与三路指数行情
# ---------------------------------------------------------------------------

def _request_with_retry(
    session: requests.Session,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    params: dict[str, Any] | None = None,
    timeout: tuple[int, int] = (10, 25),
    max_attempts: int = 3,
) -> requests.Response:
    """统一 HTTP GET：401/403/429/501 立即停手，仅对网络抖动/临时 5xx 做有限退避重试。"""
    last_exc: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            resp = session.get(url, headers=headers, params=params, timeout=timeout)
            if resp.status_code in (401, 403, 429, 501):
                raise RateLimitError(f"上游限流/拒绝 HTTP {resp.status_code} ({url})")
            if resp.status_code >= 500:
                last_exc = RuntimeError(f"上游 HTTP {resp.status_code} ({url})")
                LOG.warning("HTTP %d（第 %d/%d 次）：%s", resp.status_code, attempt, max_attempts, url)
            else:
                resp.raise_for_status()
                return resp
        except RateLimitError:
            raise
        except requests.HTTPError as exc:
            # 4xx（非 401/403/429）直接抛出
            raise RuntimeError(f"HTTP 错误：{exc}") from exc
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            LOG.warning("网络异常（第 %d/%d 次）：%s — %s", attempt, max_attempts, url, exc)
        if attempt < max_attempts:
            time.sleep(2.0 * attempt)
    raise RuntimeError(f"请求失败（重试 {max_attempts} 次）：{url} — {last_exc}")


class LeguClient:
    """维护 CookieJar 会话、动态 CSRF 与 token 的乐咕乐股客户端。"""

    def __init__(self, session: requests.Session | None = None):
        self.session = session or requests.Session()
        self.session.headers.update({
            "User-Agent": USER_AGENT,
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        })

    def fetch_market(
        self,
        slug: str,
        *,
        today: date | None = None,
    ) -> tuple[dict[str, dict[str, float | None]], dict[str, dict[str, float | None]], set[str]]:
        """获取指定拥挤度页面的 (API有效记录, 网页近期表格记录, 全量交易日历骨架)。"""
        today = today or bj_today()
        page_url = f"{LEGU_BASE}/stockdata/{slug}"
        api_url = f"{LEGU_BASE}/api/stockdata/{slug}"

        LOG.info("加载乐咕页面：%s", page_url)
        page_resp = _request_with_retry(self.session, page_url)
        html = page_resp.text
        csrf_val, csrf_header = extract_csrf(html)
        if csrf_val:
            LOG.info("已取得 %s（前 8 位 %s…）", csrf_header, csrf_val[:8])
        else:
            LOG.warning("页面未发现 _csrf 元标签，继续尝试接口请求")

        html_recent = parse_html_table(html, today=today)
        LOG.info("%s 网页表格解析到 %d 条近期记录", slug, len(html_recent))

        api_headers = {
            "Referer": page_url,
            "Accept": "application/json, text/plain, */*",
        }
        if csrf_val:
            api_headers[csrf_header] = csrf_val

        last_err: Exception | None = None
        for offset in (0, -1, 1):
            probe_day = today + timedelta(days=offset)
            token = legu_token(probe_day)
            try:
                resp = _request_with_retry(
                    self.session,
                    api_url,
                    headers=api_headers,
                    params={"token": token},
                )
                payload = resp.json()
            except RateLimitError:
                raise
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                LOG.warning("%s token 日期 %s 请求异常：%s", slug, probe_day.isoformat(), exc)
                continue

            items = payload.get("items") if isinstance(payload, dict) else None
            if isinstance(items, list) and items:
                valid, cal_dates = parse_api_items(items, today=today)
                if not valid:
                    last_err = ValueError(f"{slug} API 返回 {len(items)} 条但有效记录为 0")
                    LOG.warning("%s token 日期 %s 返回 %d 条但有效记录为 0，拒绝当作成功", slug, probe_day.isoformat(), len(items))
                    continue
                LOG.info(
                    "%s API 有效（日期 %s）：总骨架 %d 条，有效 %d 条，隐藏 %d 条",
                    slug, probe_day.isoformat(), len(cal_dates), len(valid), len(cal_dates) - len(valid),
                )
                return valid, html_recent, cal_dates
            msg = payload.get("message") if isinstance(payload, dict) else str(payload)[:120]
            LOG.warning("%s token 日期 %s 未返回有效 items：%s", slug, probe_day.isoformat(), msg)

        if html_recent:
            LOG.warning("%s API 全部 token 被拒绝（%s），本次仅使用网页近期 %d 条记录", slug, last_err, len(html_recent))
            return {}, html_recent, set(html_recent.keys())
        raise RuntimeError(f"{slug} API 与网页表格均未获取到有效数据：{last_err}")


def fetch_index_tencent(
    tcode: str,
    start: date,
    end: date,
    *,
    session: requests.Session | None = None,
) -> dict[str, float]:
    """腾讯日 K 行情（不复权，分页向前回溯，单次 800 根）。"""
    sess = session or requests.Session()
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://gu.qq.com/",
    }
    start_s = start.isoformat()
    cur_end = end
    rows: dict[str, float] = {}
    prev_earliest: str | None = None

    for page_idx in range(40):
        end_s = cur_end.isoformat()
        url = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?" + urlparse.urlencode({
            "param": f"{tcode},day,{start_s},{end_s},{TENCENT_CHUNK},",
        })
        resp = _request_with_retry(sess, url, headers=headers)
        data = resp.json()
        node = (data.get("data") or {}).get(tcode) or {}
        klines = node.get("day") or node.get("qfqday") or []
        if not klines:
            break
        page: list[tuple[str, float]] = []
        for bar in klines:
            if not isinstance(bar, (list, tuple)) or len(bar) < 3:
                continue
            d = parse_date_str(bar[0])
            c = to_float(bar[2])
            if d and c is not None and c > 0 and start_s <= d <= end.isoformat():
                page.append((d, c))
        if not page:
            break
        for d, c in page:
            rows[d] = c
        earliest = min(d for d, _ in page)
        if earliest <= start_s or (prev_earliest is not None and earliest >= prev_earliest):
            break
        prev_earliest = earliest
        cur_end = date.fromisoformat(earliest) - timedelta(days=1)
        if cur_end < start:
            break
        if page_idx >= 0:
            time.sleep(0.35)
    return rows


def fetch_index_sina(
    tcode: str,
    start: date,
    end: date,
    *,
    session: requests.Session | None = None,
) -> dict[str, float]:
    """新浪财经指数日 K 行情（不复权单次请求，适合日常增量与备选回退）。"""
    sess = session or requests.Session()
    headers = {
        "User-Agent": USER_AGENT,
        "Referer": "https://finance.sina.com.cn/",
    }
    anchor_end = max(end, bj_today())
    span_days = max(30, int((anchor_end - start).days * 0.8) + 60)
    datalen = min(4000, max(100, span_days))
    url = (
        "https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_k=/"
        f"CN_MarketDataService.getKLineData?symbol={tcode}&scale=240&ma=no&datalen={datalen}"
    )
    resp = _request_with_retry(sess, url, headers=headers)
    m = re.search(r"\[.*\]", resp.text, flags=re.S)
    if not m:
        raise ValueError(f"新浪指数 K 线返回无法解析（{tcode}）")
    items = json.loads(m.group(0))
    rows: dict[str, float] = {}
    start_s, end_s = start.isoformat(), end.isoformat()
    for it in items:
        if not isinstance(it, dict):
            continue
        d = parse_date_str(it.get("day"))
        c = to_float(it.get("close"))
        if d and c is not None and c > 0 and start_s <= d <= end_s:
            rows[d] = c
    return rows


def fetch_index_eastmoney(
    secid: str,
    start: date,
    end: date,
    *,
    session: requests.Session | None = None,
) -> dict[str, float]:
    """东方财富指数日 K 行情（不复权，第三兜底源）。"""
    sess = session or requests.Session()
    params = {
        "secid": secid,
        "fields1": "f1,f2,f3,f4,f5,f6",
        "fields2": "f51,f52,f53,f54,f55,f56",
        "klt": "101",
        "fqt": "0",
        "beg": start.strftime("%Y%m%d"),
        "end": end.strftime("%Y%m%d"),
        "lmt": "5000",
    }
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://quote.eastmoney.com/",
    }
    last_err: Exception | None = None
    for host in ("https://push2his.eastmoney.com", "https://48.push2his.eastmoney.com"):
        url = f"{host}/api/qt/stock/kline/get"
        try:
            resp = _request_with_retry(sess, url, headers=headers, params=params, max_attempts=2)
            klines = ((resp.json().get("data") or {}).get("klines")) or []
            rows: dict[str, float] = {}
            for line in klines:
                parts = str(line).split(",")
                if len(parts) < 3:
                    continue
                d = parse_date_str(parts[0])
                c = to_float(parts[2])
                if d and c is not None and c > 0:
                    rows[d] = c
            if rows:
                return rows
        except RateLimitError:
            raise
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            LOG.warning("东财指数 %s 失败（%s）：%s", secid, host, exc)
    raise RuntimeError(f"东方财富指数 {secid} 获取失败：{last_err}")


def fetch_index_closes(
    code: str,
    start: date,
    end: date,
    *,
    session: requests.Session | None = None,
    disabled_providers: set[str] | None = None,
) -> tuple[dict[str, float], str]:
    """三路回退获取指数收盘价（带单次运行熔断器）。

    - 增量短窗口（<= 180 天）优先新浪单次请求，大幅降低请求密度；
    - 长历史回溯优先腾讯分页；
    - 任意通道触发 401/403/429/501 限流时自动熔断该通道并无缝切换备选通道，不重复试探限流源。
    """
    meta = INDEX_META[code]
    tcode, secid = meta["tcode"], meta["secid"]
    disabled = disabled_providers if disabled_providers is not None else set()
    errors: list[str] = []

    if (end - start).days <= 180:
        order = (
            ("sina", lambda: fetch_index_sina(tcode, start, end, session=session)),
            ("tencent", lambda: fetch_index_tencent(tcode, start, end, session=session)),
            ("eastmoney", lambda: fetch_index_eastmoney(secid, start, end, session=session)),
        )
    else:
        order = (
            ("tencent", lambda: fetch_index_tencent(tcode, start, end, session=session)),
            ("sina", lambda: fetch_index_sina(tcode, start, end, session=session)),
            ("eastmoney", lambda: fetch_index_eastmoney(secid, start, end, session=session)),
        )

    for label, fn in order:
        if label in disabled:
            errors.append(f"{label}: circuit-open")
            continue
        try:
            rows = fn()
            if rows:
                return rows, label
            errors.append(f"{label}: empty")
        except RateLimitError as exc:
            disabled.add(label)
            errors.append(f"{label}(ratelimit): {exc}")
            LOG.warning("指数通道 %s 触发限流/拒绝，本次运行熔断并切换下一通道：%s", label, exc)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{label}: {exc}")
            LOG.warning("指数 %s (%s) %s 失败：%s", meta["name"], code, label, exc)
    raise RuntimeError(f"指数 {code} 全部来源失败：" + " ; ".join(errors))


# ---------------------------------------------------------------------------
# 主协调流程
# ---------------------------------------------------------------------------

def run(
    snapshot_path: Path,
    index_snapshot_path: Path,
    *,
    interval: float = 2.5,
    skip_indexes: bool = False,
    full_index_refresh: bool = False,
    now: datetime | None = None,
    emit_ci_annotation: bool = False,
    legu_client: LeguClient | None = None,
) -> int:
    """执行一次低频全量/增量抓取并原子写回快照。"""
    today = bj_today(now)
    market_data = read_snapshot(snapshot_path)
    index_data = read_index_snapshot(index_snapshot_path)

    client = legu_client or LeguClient()
    market_ok = 0
    market_errs: list[str] = []

    for idx, mkey in enumerate(MARKET_KEYS):
        if idx > 0 and interval > 0:
            time.sleep(interval)
        meta = MARKETS[mkey]
        try:
            api_valid, html_recent, cal_dates = _hard_timeout(90)(client.fetch_market)(
                meta["slug"], today=today
            )
            merged, stats = merge_market_series(
                market_data[mkey], api_valid, html_recent, cal_dates
            )
            market_data[mkey] = merged
            market_ok += 1
            LOG.info(
                "[%s] 合并完成：有效 %d 日（新增 %d，回填缺口 %d，剩余缺口 %d）",
                meta["short_name"],
                stats["after_valid"],
                stats["added_valid"],
                stats["backfilled_gaps"],
                stats["remaining_gaps"],
            )
        except RateLimitError as exc:
            market_errs.append(f"{mkey}(ratelimit): {exc}")
            LOG.error("[%s] 触发上游限流，停止后续乐咕请求：%s", meta["short_name"], exc)
            break
        except Exception as exc:  # noqa: BLE001
            market_errs.append(f"{mkey}: {exc}")
            LOG.warning("[%s] 抓取失败，保留本地历史快照：%s", meta["short_name"], exc)

    if market_ok == 0:
        LOG.warning("三大拥挤度来源全部失败，不修改 snapshot.csv。")
        if os.environ.get("GITHUB_ACTIONS") == "true":
            if emit_ci_annotation:
                diag = " ; ".join(" ".join(e.split()) for e in market_errs)[:600]
                print(f"::warning title=大盘拥挤度抓取诊断::{diag}", flush=True)
            return 1
        return 0

    # 先持久化拥挤度快照
    total_rows = write_snapshot(snapshot_path, market_data)
    LOG.info("已原子写回 %s（共 %d 个交易日历行）", snapshot_path, total_rows)

    all_cal_dates = sorted({d for series in market_data.values() for d in series})

    # 增量更新 8 只预设宽基指数（先拉官方 K 线，避免被乐咕自带收盘价掩盖缺口）
    if not skip_indexes:
        idx_session = requests.Session()
        disabled_providers: set[str] = set()
        idx_ok = 0
        for idx_i, code in enumerate(INDEX_CODES):
            if idx_i > 0 and interval > 0:
                time.sleep(max(0.5, interval * 0.5))
            existing_map = index_data.setdefault(code, {})
            if existing_map and not full_index_refresh:
                first_day = min(existing_map)
                last_day = date.fromisoformat(max(existing_map))
                fetch_start = max(HISTORY_START, last_day - timedelta(days=INCREMENTAL_OVERLAP_DAYS))
                # 若在已有指数起点之后仍有交易日历缺口，把拉取起点前移以补齐
                missing_after_start = [d for d in all_cal_dates if d >= first_day and d not in existing_map]
                if missing_after_start:
                    fetch_start = min(fetch_start, date.fromisoformat(missing_after_start[0]))
            else:
                fetch_start = HISTORY_START
            try:
                fresh, src = _hard_timeout(90)(fetch_index_closes)(
                    code,
                    fetch_start,
                    today,
                    session=idx_session,
                    disabled_providers=disabled_providers,
                )
                before_n = len(existing_map)
                if full_index_refresh:
                    existing_map.update(fresh)
                else:
                    for d_str, close_val in fresh.items():
                        if d_str not in existing_map:
                            existing_map[d_str] = close_val
                        else:
                            old_val = existing_map[d_str]
                            if old_val > 0 and abs(close_val - old_val) / old_val > 0.005:
                                LOG.warning(
                                    "[指数 %s] 重叠日 %s 收盘价差异较大（旧=%.4f 新=%.4f，来源=%s），保留原值",
                                    code, d_str, old_val, close_val, src,
                                )
                idx_ok += 1
                LOG.info(
                    "[指数 %s %s] 来源=%s，区间=%s~%s，共 %d 日（新增 %d）",
                    code, INDEX_META[code]["name"], src,
                    fetch_start.isoformat(), today.isoformat(),
                    len(existing_map), len(existing_map) - before_n,
                )
            except Exception as exc:  # noqa: BLE001
                LOG.warning("[指数 %s] 更新失败，保留本地缓存：%s", code, exc)

        # 用乐咕自带的三大基准指数收盘价作为最后保底（仅补仍缺失的日期，不覆盖官方 K 线）
        for mkey, meta in MARKETS.items():
            bcode = meta["benchmark_code"]
            bmap = index_data.setdefault(bcode, {})
            for day, rec in market_data[mkey].items():
                if rec is not None and rec.get("close") is not None and day not in bmap:
                    bmap[day] = float(rec["close"])

        if idx_ok > 0 or any(index_data.values()):
            idx_rows = write_index_snapshot(index_snapshot_path, index_data)
            LOG.info("已原子写回 %s（共 %d 个交易日）", index_snapshot_path, idx_rows)

    if market_errs and os.environ.get("GITHUB_ACTIONS") == "true" and emit_ci_annotation:
        diag = " ; ".join(" ".join(e.split()) for e in market_errs)[:600]
        print(f"::warning title=大盘拥挤度部分市场未更新::{diag}", flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="大盘拥挤度（全A/深市/创业板）及宽基指数增量抓取")
    parser.add_argument("--snapshot", type=Path, default=ROOT / "snapshot.csv",
                        help="三市场拥挤度快照路径（默认 congestion/snapshot.csv）")
    parser.add_argument("--index-snapshot", type=Path, default=ROOT / "index_snapshot.csv",
                        help="八只宽基指数快照路径（默认 congestion/index_snapshot.csv）")
    parser.add_argument("--interval", type=float, default=2.5,
                        help="市场/接口之间的礼貌间隔秒数（默认 2.5）")
    parser.add_argument("--skip-indexes", action="store_true",
                        help="跳过宽基指数行情更新")
    parser.add_argument("--full-index-refresh", action="store_true",
                        help="强制全量重拉全部 8 只指数自 2011 年起的收盘价")
    parser.add_argument("--import-csv", type=Path,
                        help="可选：从本地 CSV（如旧 congestion_cache.csv）校验回填指定市场")
    parser.add_argument("--import-market", choices=list(MARKET_KEYS), default="ashares",
                        help="配合 --import-csv 指定目标市场（默认 ashares）")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.StreamHandler(), logging.FileHandler("run.log", encoding="utf-8")],
    )
    try:
        if args.import_csv:
            stats = import_local_csv(args.snapshot, args.import_csv, args.import_market)
            LOG.info("本地 CSV 导入完成（%s）：%s", args.import_market, stats)
            return 0
        return run(
            args.snapshot,
            args.index_snapshot,
            interval=args.interval,
            skip_indexes=args.skip_indexes,
            full_index_refresh=args.full_index_refresh,
            emit_ci_annotation=True,
        )
    except Exception:
        LOG.exception("大盘拥挤度抓取异常：保留原快照不变")
        return 1 if os.environ.get("GITHUB_ACTIONS") == "true" else 0


if __name__ == "__main__":
    raise SystemExit(main())
