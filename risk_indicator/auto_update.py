#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""沪深300ETF风险指标每日两阶段自动更新：

阶段 A（盘后分母快照，建议北京时间 15:30+）：
  1. 查询腾讯 sh000300 行情，校验已收盘（>=15:00）且非盘中；周末/节假日自动沿用最后交易日并跳过已有日期。
  2. 下载中证指数官网 000300cons.xls，校验 300 只唯一成分股。
  3. 批量查询腾讯行情（每批 60 只，共 5 次），按 价格 × 流通股本（无股本时回退流通市值）求和，
     并与 sh000300 指数流通市值交叉校验（误差 <= 0.5%）。
  4. 原子写入 risk_indicator/auto_float_cap.csv（绝不覆盖 ratio_snapshot.csv / market_cap_history.csv 已有日期）。

阶段 B（同日四只ETF净资产与指数合成，通常在次日盘前 09:17 运行）：
  1. 按 strict gap-free 原则检查 last_snapshot_date 之后的交易日，若出现分母缺口则拒绝跳过并报错。
  2. 顺序核验上交所/深交所清算份额及天天基金单位净值，在首个尚未公布的日期处正常停止。
  3. 对连续齐全的日期重建四只ETF净资产合计与占比，经 build() 全量校验后原子替换 ratio_snapshot.csv 与 docs/risk.html。
"""
from __future__ import annotations

import argparse
import csv
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
import functools
import io
import logging
import math
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from zoneinfo import ZoneInfo

import requests
import xlrd

try:
    from .build import FIELDS, build, load_snapshot
    from .fetch_etf import (
        CODES,
        HEADERS,
        fetch_index,
        fetch_nav,
        fetch_shares_sse,
        fetch_shares_szse,
    )
    from .weekly_update import MARKET_COLS, MARKET_HISTORY, PAGE, SEED
except ImportError:
    from build import FIELDS, build, load_snapshot
    from fetch_etf import (
        CODES,
        HEADERS,
        fetch_index,
        fetch_nav,
        fetch_shares_sse,
        fetch_shares_szse,
    )
    from weekly_update import MARKET_COLS, MARKET_HISTORY, PAGE, SEED

ROOT = Path(__file__).resolve().parents[1]
AUTO_CAP = ROOT / "risk_indicator" / "auto_float_cap.csv"
AUTO_CAP_COLS = (
    "date",
    "float_mv",
    "constituent_count",
    "cons_date",
    "index_float_mv_yi",
    "source",
)
CONS_XLS_URL = (
    "https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/file/"
    "autofile/cons/000300cons.xls"
)
TENCENT_QUOTE_URL = "https://qt.gtimg.cn/q="
BJ = ZoneInfo("Asia/Shanghai")
LOG = logging.getLogger("risk-auto")
CROSS_CHECK_TOL = Decimal("0.005")
BATCH_SIZE = 60


def _hard_timeout(seconds: float):
    """守护线程硬超时，避免 CI 步骤因网络挂起卡死。"""

    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            box: dict = {}

            def work():
                try:
                    box["v"] = fn(*args, **kwargs)
                except BaseException as exc:  # noqa: BLE001
                    box["e"] = exc

            thread = threading.Thread(target=work, daemon=True)
            thread.start()
            thread.join(seconds)
            if thread.is_alive():
                raise TimeoutError(f"{fn.__name__} 超过 {seconds:.0f}s 未返回，放弃本阶段")
            if "e" in box:
                raise box["e"]
            return box["v"]

        return wrapper

    return deco


def _normalize_date(raw: object) -> str:
    text = str(raw).strip()
    if isinstance(raw, float) and raw.is_integer():
        text = str(int(raw))
    text = text[:10]
    if re.fullmatch(r"\d{8}", text):
        text = f"{text[:4]}-{text[4:6]}-{text[6:8]}"
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        raise ValueError(f"无效日期：{raw!r}")
    parsed = date.fromisoformat(text)
    if parsed.weekday() > 4:
        raise ValueError(f"非工作日交易日期：{text}")
    return text


def _normalize_code(raw: object, *, width: int = 6) -> str:
    if isinstance(raw, float) and raw.is_integer():
        text = str(int(raw))
    else:
        text = str(raw).strip()
        if text.endswith(".0") and text[:-2].isdigit():
            text = text[:-2]
    if not text.isdigit():
        raise ValueError(f"无效证券代码：{raw!r}")
    return text.zfill(width)


def _to_decimal(raw: object, desc: str) -> Decimal:
    try:
        val = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{desc} 无法解析：{raw!r}") from exc
    if not val.is_finite():
        raise ValueError(f"{desc} 非有限数值：{raw!r}")
    return val


def parse_cons_xls(raw_bytes: bytes) -> tuple[str, list[tuple[str, str]]]:
    """解析中证官网 000300cons.xls，返回 (cons_date, [(sh600519, 600519), ...])。"""
    book = xlrd.open_workbook(file_contents=raw_bytes)
    sheet = book.sheet_by_index(0)
    if sheet.nrows < 2:
        raise ValueError("000300cons.xls 数据为空")
    headers = [str(v).strip() for v in sheet.row_values(0)]

    def find_col(*keywords: str, exclude: tuple[str, ...] = ()) -> int:
        for i, name in enumerate(headers):
            if any(ex in name for ex in exclude):
                continue
            if any(kw in name for kw in keywords):
                return i
        raise ValueError(f"000300cons.xls 缺少列 {keywords}，表头={headers}")

    date_col = find_col("日期", "Date")
    idx_col = find_col("指数代码", "Index Code")
    code_col = find_col("成份券代码", "成分券代码", "Constituent Code")
    exch_col = find_col("交易所", "Exchange", exclude=("英文", "Eng"))

    cons_dates: set[str] = set()
    constituents: list[tuple[str, str]] = []
    seen_codes: set[str] = set()
    for r in range(1, sheet.nrows):
        row = sheet.row_values(r)
        if not any(str(x).strip() for x in row):
            continue
        idx_code = _normalize_code(row[idx_col])
        if idx_code != "000300":
            raise ValueError(f"000300cons.xls 第{r + 1}行指数代码非000300：{idx_code}")
        cons_dates.add(_normalize_date(row[date_col]))
        code = _normalize_code(row[code_col])
        if code in seen_codes:
            raise ValueError(f"000300cons.xls 存在重复成分股代码：{code}")
        seen_codes.add(code)
        exch = str(row[exch_col]).strip()
        if "上海" in exch or "Shanghai" in exch:
            prefix = "sh"
        elif "深圳" in exch or "Shenzhen" in exch:
            prefix = "sz"
        else:
            raise ValueError(f"000300cons.xls 第{r + 1}行未知交易所：{exch!r}")
        constituents.append((prefix + code, code))

    if len(cons_dates) != 1:
        raise ValueError(f"000300cons.xls 包含多个成分日期：{sorted(cons_dates)}")
    if len(constituents) != 300:
        raise ValueError(f"000300cons.xls 成分股数量非300：{len(constituents)}")
    return next(iter(cons_dates)), constituents


def parse_tencent_quotes(text: str) -> dict[str, list[str]]:
    """解析腾讯行情返回文本，返回 {symbol: fields}。"""
    result: dict[str, list[str]] = {}
    for chunk in text.split(";"):
        chunk = chunk.strip()
        if not chunk or "=" not in chunk or '"' not in chunk:
            continue
        head, body = chunk.split("=", 1)
        sym = head.strip()
        if sym.startswith("v_"):
            sym = sym[2:]
        parts = body.split('"')[1].split("~")
        result[sym] = parts
    return result


def inspect_index_quote(index_quote: list[str], *, now: datetime) -> tuple[str, str, str, Decimal] | None:
    """校验 sh000300 行情是否已收盘；未收盘或盘中返回 None。"""
    if len(index_quote) < 46:
        raise ValueError(f"sh000300 行情字段不足：{len(index_quote)}")
    ts = index_quote[30].strip()
    if len(ts) < 12 or not ts[:12].isdigit():
        raise ValueError(f"sh000300 行情时间戳无效：{ts!r}")
    q_date_raw, q_hhmm = ts[:8], ts[8:12]
    q_date = _normalize_date(q_date_raw)
    bj_now = now.astimezone(BJ)
    if q_hhmm < "1500":
        LOG.info("指数行情尚未收盘（%s %s），跳过分母快照", q_date, q_hhmm)
        return None
    if q_date == bj_now.date().isoformat() and bj_now.strftime("%H%M") < "1505":
        LOG.info("当前北京时间 %s 早于 15:05，跳过当日盘中分母快照", bj_now.strftime("%H:%M"))
        return None
    if q_date > bj_now.date().isoformat():
        raise ValueError(f"指数行情返回未来日期：{q_date}")
    index_float_mv_yi = _to_decimal(index_quote[44], "sh000300 流通市值(亿元)")
    if index_float_mv_yi <= 0:
        raise ValueError(f"sh000300 流通市值非正：{index_float_mv_yi}")
    return q_date, q_date_raw, q_hhmm, index_float_mv_yi


def compute_float_cap(
    cons_date: str,
    constituents: list[tuple[str, str]],
    quotes: dict[str, list[str]],
    index_quote: list[str],
    *,
    now: datetime,
    tol: Decimal = CROSS_CHECK_TOL,
) -> dict | None:
    """用 300 只成分股汇总人民币元流通市值，并与 sh000300 指数流通市值交叉校验。"""
    if len(constituents) != 300:
        raise ValueError(f"成分股数量非300：{len(constituents)}")
    idx_info = inspect_index_quote(index_quote, now=now)
    if idx_info is None:
        return None
    q_date, q_date_raw, _, index_float_mv_yi = idx_info

    total_float_mv = Decimal("0")
    for sym, code in constituents:
        parts = quotes.get(sym)
        if parts is None or len(parts) < 46:
            raise ValueError(f"成分股 {sym} 行情缺失或字段不足")
        if parts[2].strip().zfill(6) != code:
            raise ValueError(f"成分股 {sym} 返回代码不符：{parts[2]!r}")
        price = _to_decimal(parts[3], f"{sym} 收盘价")
        prev_close = _to_decimal(parts[4], f"{sym} 昨收价")
        vol_text = parts[6].strip()
        is_zero_vol = vol_text == "" or _to_decimal(vol_text, f"{sym} 成交量") == 0
        ts = parts[30].strip()
        if price < 0:
            raise ValueError(f"{sym} 收盘价为负：{price}")
        if price > 0:
            if len(ts) < 12 or not ts[:12].isdigit():
                raise ValueError(f"{sym} 行情时间戳无效：{ts!r}")
            stale_suspended = is_zero_vol and ts[:8] < q_date_raw
            if not stale_suspended and (ts[:8] != q_date_raw or ts[8:12] < "1500"):
                raise ValueError(f"{sym} 行情时间戳未对齐收盘（预期 {q_date_raw} >=1500）：{ts}")
            eff_price = price
        else:
            if not is_zero_vol:
                raise ValueError(f"{sym} 收盘价为 0 但成交量非零：{vol_text!r}")
            if prev_close <= 0:
                raise ValueError(f"{sym} 停牌且昨收价无效：{prev_close}")
            eff_price = prev_close

        used_shares = False
        if len(parts) > 72 and parts[72].strip():
            float_shares = _to_decimal(parts[72], f"{sym} 流通股本")
            if float_shares < 0:
                raise ValueError(f"{sym} 流通股本为负：{float_shares}")
            if float_shares > 0:
                mv = eff_price * float_shares
                used_shares = True
        if not used_shares:
            mv_yi = _to_decimal(parts[44], f"{sym} 流通市值(亿元)")
            mv = mv_yi * Decimal("100000000")
        if not mv.is_finite() or mv <= 0:
            raise ValueError(f"{sym} 流通市值非正：{mv}")
        total_float_mv += mv

    index_float_mv = index_float_mv_yi * Decimal("100000000")
    rel_diff = abs(total_float_mv - index_float_mv) / index_float_mv
    if rel_diff > tol:
        raise ValueError(
            f"{q_date} 成分股汇总流通市值与指数流通市值差异过大："
            f"{rel_diff * 100:.4f}% > {tol * 100:.2f}%"
        )
    LOG.info(
        "%s 分母核验通过：300只汇总=%s元，指数=%s亿元，相对差=%.5f%%（成分表日=%s）",
        q_date,
        total_float_mv.quantize(Decimal("0.01")),
        index_float_mv_yi,
        rel_diff * 100,
        cons_date,
    )
    return {
        "date": q_date,
        "float_mv": str(total_float_mv.quantize(Decimal("0.01"))),
        "constituent_count": str(len(constituents)),
        "cons_date": cons_date,
        "index_float_mv_yi": str(index_float_mv_yi),
        "source": "csindex_cons+tencent",
    }


def read_auto_caps(path: Path) -> dict[str, dict[str, str]]:
    if not path.exists():
        return {}
    out: dict[str, dict[str, str]] = {}
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        if tuple(reader.fieldnames or ()) != AUTO_CAP_COLS:
            raise ValueError(f"auto_float_cap.csv 表头须为 {','.join(AUTO_CAP_COLS)}")
        for line, row in enumerate(reader, 2):
            if None in row or any(v is None or not v.strip() for v in row.values()):
                raise ValueError(f"auto_float_cap.csv 第{line}行存在空值或多余字段")
            day = _normalize_date(row["date"])
            if day in out:
                raise ValueError(f"auto_float_cap.csv 第{line}行日期重复：{day}")
            mv = _to_decimal(row["float_mv"], f"auto_float_cap.csv 第{line}行 float_mv")
            if mv <= 0:
                raise ValueError(f"auto_float_cap.csv 第{line}行 float_mv 非正")
            out[day] = {k: row[k].strip() for k in AUTO_CAP_COLS}
    return out


def _atomic_write_text(target: Path, text: str, *, encoding: str = "utf-8") -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="") as fh:
            fh.write(text)
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, target)
    finally:
        if tmp_path.exists():
            tmp_path.unlink()


def upsert_auto_cap(path: Path, record: dict, *, skip_dates: set[str]) -> str:
    """幂等写入 auto_float_cap.csv；已有同花顺历史或快照日期绝不覆盖。"""
    day = _normalize_date(record["date"])
    if day in skip_dates:
        LOG.info("%s 已存在于快照或同花顺历史中，跳过写入自动分母表", day)
        return "skipped_existing"
    existing = read_auto_caps(path)
    action = "replaced" if day in existing else "appended"
    existing[day] = {k: str(record[k]).strip() for k in AUTO_CAP_COLS}
    buf = io.StringIO(newline="")
    writer = csv.DictWriter(buf, fieldnames=list(AUTO_CAP_COLS), lineterminator="\n")
    writer.writeheader()
    for d in sorted(existing):
        writer.writerow(existing[d])
    _atomic_write_text(path, buf.getvalue(), encoding="utf-8")
    return action


def _read_market_float_caps(history_path: Path) -> dict[str, str]:
    with history_path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        if tuple(reader.fieldnames or ()) != MARKET_COLS:
            raise ValueError("历史三列市值表结构不符")
        return {row["date"].strip(): row["float_mv"].strip() for row in reader}


def _read_snapshot_rows(snapshot_path: Path) -> list[dict[str, str]]:
    with snapshot_path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        if tuple(reader.fieldnames or ()) != FIELDS:
            raise ValueError("ratio_snapshot.csv 表头不符")
        return list(reader)


def _http_get_with_retry(
    session: requests.Session, url: str, *, headers: dict[str, str], timeout: int = 25
) -> requests.Response:
    for trial in range(3):
        try:
            resp = session.get(url, headers=headers, timeout=timeout)
            resp.raise_for_status()
            return resp
        except requests.RequestException:
            if trial == 2:
                raise
            time.sleep(trial + 1)
    raise AssertionError("unreachable")


@_hard_timeout(60)
def capture_today_float_cap(
    *,
    snapshot_path: Path,
    history_path: Path,
    auto_cap_path: Path,
    session: requests.Session | None = None,
    now: datetime | None = None,
) -> str:
    """阶段 A：抓取并保存最新已收盘交易日的沪深300流通市值分母。"""
    bj_now = now or datetime.now(BJ)
    req_session = session or requests.Session()
    if session is None:
        req_session.headers.update(HEADERS)

    idx_resp = _http_get_with_retry(
        req_session,
        TENCENT_QUOTE_URL + "sh000300",
        headers={"Referer": "https://gu.qq.com/"},
        timeout=20,
    )
    idx_quotes = parse_tencent_quotes(idx_resp.content.decode("gbk", errors="replace"))
    index_quote = idx_quotes.get("sh000300")
    if index_quote is None:
        raise ValueError("腾讯行情未返回 sh000300")

    idx_info = inspect_index_quote(index_quote, now=bj_now)
    if idx_info is None:
        return "skipped_preclose"
    q_date = idx_info[0]

    snap_dates = {r["date"].strip() for r in _read_snapshot_rows(snapshot_path)}
    hist_dates = set(_read_market_float_caps(history_path))
    auto_dates = set(read_auto_caps(auto_cap_path))
    skip_dates = snap_dates | hist_dates | auto_dates
    if q_date in skip_dates:
        LOG.info("%s 已存在于快照、同花顺历史或自动分母表中，跳过抓取成分股", q_date)
        return "skipped_existing"

    cons_resp = _http_get_with_retry(
        req_session,
        CONS_XLS_URL,
        headers={"Referer": "https://www.csindex.com.cn/"},
        timeout=25,
    )
    cons_date, constituents = parse_cons_xls(cons_resp.content)

    quotes: dict[str, list[str]] = {}
    for i in range(0, len(constituents), BATCH_SIZE):
        batch_syms = [sym for sym, _ in constituents[i : i + BATCH_SIZE]]
        resp = _http_get_with_retry(
            req_session,
            TENCENT_QUOTE_URL + ",".join(batch_syms),
            headers={"Referer": "https://gu.qq.com/"},
            timeout=20,
        )
        quotes.update(parse_tencent_quotes(resp.content.decode("gbk", errors="replace")))
        if i + BATCH_SIZE < len(constituents):
            time.sleep(0.3)

    record = compute_float_cap(
        cons_date, constituents, quotes, index_quote, now=bj_now
    )
    if record is None:
        return "skipped_preclose"
    return upsert_auto_cap(auto_cap_path, record, skip_dates=skip_dates)


def synthesize_ready_rows(
    snapshot_path: Path,
    html_path: Path,
    *,
    history_path: Path = MARKET_HISTORY,
    auto_cap_path: Path = AUTO_CAP,
    session: requests.Session | None = None,
    index_fetcher=fetch_index,
    sse_fetcher=fetch_shares_sse,
    szse_fetcher=fetch_shares_szse,
    nav_fetcher=fetch_nav,
    now: datetime | None = None,
    pause: float = 0.3,
) -> tuple[int, str]:
    """阶段 B：将分母与同日四只ETF份额/净值对齐，按连续前缀原子更新快照与网页。"""
    del now  # 预留参数，便于统一测试签名与未来拓展。
    before = load_snapshot(snapshot_path)
    original = _read_snapshot_rows(snapshot_path)
    last = before["end"]

    hist_caps = _read_market_float_caps(history_path)
    auto_caps = read_auto_caps(auto_cap_path)
    avail_caps = {d: row["float_mv"] for d, row in auto_caps.items()}
    avail_caps.update(hist_caps)

    pending_dates = sorted(d for d in avail_caps if d > last)
    if not pending_dates:
        LOG.info("无待合成的新分母日期（当前快照截至 %s）", last)
        return 0, "no_pending_caps"

    start_query = (date.fromisoformat(last) + timedelta(days=1)).isoformat()
    end_query = pending_dates[-1]
    req_session = session or requests.Session()
    if session is None:
        req_session.headers.update(HEADERS)

    index_items = index_fetcher(req_session, start_query, end_query)
    if not index_items:
        LOG.info("中证指数在 %s—%s 无新增交易日", start_query, end_query)
        return 0, "no_index_dates"

    index_dates = [d for d, _ in index_items]
    missing_caps = [d for d in index_dates if d not in avail_caps]
    if missing_caps:
        raise ValueError(
            f"缺口保护：缺少以下交易日的流通市值分母 {missing_caps}，拒绝跳过缺口发布"
        )

    try:
        szse_shares = szse_fetcher(index_dates[0], index_dates[-1], session=req_session)
    except ValueError as exc:
        msg = str(exc)
        if "为空" in msg and "字段变更" not in msg:
            LOG.info("深交所 159919 份额尚未公布（%s），等待下次更新", exc)
            return 0, "waiting_szse"
        raise

    nav_by_code = {
        code: nav_fetcher(req_session, code, index_dates[0], index_dates[-1], pause)
        for code in CODES
    }

    added: list[dict[str, str | int | float]] = []
    for d, close in index_items:
        if (d, "159919") not in szse_shares:
            LOG.info("等待 %s 深交所 159919 份额公布", d)
            break
        if any(d not in nav_by_code[code] for code in CODES):
            LOG.info("等待 %s 天天基金四只ETF单位净值公布", d)
            break
        try:
            sse_day = sse_fetcher(req_session, [d], pause)
        except ValueError as exc:
            msg = str(exc)
            if ("为空" in msg or "缺失" in msg) and "日期不符" not in msg:
                LOG.info("等待 %s 上交所 ETF 份额公布（%s）", d, exc)
                break
            raise
        if any((d, code) not in sse_day for code in CODES[:3]):
            LOG.info("等待 %s 上交所三只 ETF 份额齐全", d)
            break

        shares = {**sse_day, (d, "159919"): szse_shares[(d, "159919")]}
        values = [shares[(d, code)] * nav_by_code[code][d] for code in CODES]
        total = math.fsum(values)
        cap_dec = _to_decimal(avail_caps[d], f"{d} 流通市值分母")
        ratio = Decimal(str(total)) / cap_dec * 100
        row: dict[str, str | int | float] = {
            "date": d,
            "csi300_close": close,
            "complete_fund_count": 4,
            "total_aum_yuan": total,
            "csi300_circulating_cap_yuan": avail_caps[d],
            "ratio_pct": str(ratio),
        }
        row.update({f"aum_{code}_yuan": val for code, val in zip(CODES, values)})
        added.append(row)

    if not added:
        return 0, "waiting_etf_data"

    buf = io.StringIO(newline="")
    writer = csv.DictWriter(buf, fieldnames=list(FIELDS), lineterminator="\n")
    writer.writeheader()
    writer.writerows(original)
    writer.writerows(added)

    with tempfile.TemporaryDirectory(prefix="risk-auto-", dir=snapshot_path.parent) as tmp:
        temp_dir = Path(tmp)
        temp_csv = temp_dir / "ratio_snapshot.csv"
        temp_html = temp_dir / "risk.html"
        temp_csv.write_text(buf.getvalue(), encoding="utf-8-sig")
        payload = build(temp_csv, temp_html)
        expected_count = len(original) + len(added)
        if payload["count"] != expected_count or payload["end"] != added[-1]["date"]:
            raise ValueError("自动合成回读校验失败，放弃替换")
        csv_bytes = temp_csv.read_bytes()
        html_bytes = temp_html.read_bytes()

    csv_fd, csv_tmp_name = tempfile.mkstemp(prefix=".ratio_snapshot-", suffix=".tmp", dir=str(snapshot_path.parent))
    html_fd, html_tmp_name = tempfile.mkstemp(prefix=".risk-", suffix=".tmp", dir=str(html_path.parent))
    csv_tmp, html_tmp = Path(csv_tmp_name), Path(html_tmp_name)
    try:
        with os.fdopen(csv_fd, "wb") as f_csv:
            f_csv.write(csv_bytes)
        with os.fdopen(html_fd, "wb") as f_html:
            f_html.write(html_bytes)
        os.chmod(csv_tmp, 0o644)
        os.chmod(html_tmp, 0o644)
        os.replace(csv_tmp, snapshot_path)
        os.replace(html_tmp, html_path)
    finally:
        for p in (csv_tmp, html_tmp):
            if p.exists():
                p.unlink()

    LOG.info("自动合成完成：新增 %d 日，最新截至 %s", len(added), added[-1]["date"])
    return len(added), "updated"


def run(
    *,
    snapshot_path: Path = SEED,
    html_path: Path = PAGE,
    history_path: Path = MARKET_HISTORY,
    auto_cap_path: Path = AUTO_CAP,
    skip_capture: bool = False,
    skip_synthesize: bool = False,
    now: datetime | None = None,
) -> int:
    bj_now = now or datetime.now(BJ)
    session = requests.Session()
    session.headers.update(HEADERS)
    in_ci = os.environ.get("GITHUB_ACTIONS") == "true"
    had_error = False

    if not skip_capture:
        try:
            cap_status = capture_today_float_cap(
                snapshot_path=snapshot_path,
                history_path=history_path,
                auto_cap_path=auto_cap_path,
                session=session,
                now=bj_now,
            )
            LOG.info("阶段 A（分母快照）结果：%s", cap_status)
        except Exception:  # noqa: BLE001
            had_error = True
            LOG.exception("阶段 A（分母快照）失败")

    if not skip_synthesize:
        try:
            added, synth_status = _hard_timeout(90)(synthesize_ready_rows)(
                snapshot_path,
                html_path,
                history_path=history_path,
                auto_cap_path=auto_cap_path,
                session=session,
                now=bj_now,
            )
            LOG.info("阶段 B（ETF 合成）结果：%s（新增 %d 日）", synth_status, added)
        except Exception:  # noqa: BLE001
            had_error = True
            LOG.exception("阶段 B（ETF 合成）失败")

    if had_error and in_ci:
        LOG.error("CI 环境：风险指标自动更新存在失败阶段，返回非零退出码")
        return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="沪深300ETF风险指标每日两阶段自动更新")
    parser.add_argument("--snapshot", type=Path, default=SEED, help="ratio_snapshot.csv 路径")
    parser.add_argument("--output", type=Path, default=PAGE, help="docs/risk.html 路径")
    parser.add_argument("--market-history", type=Path, default=MARKET_HISTORY, help="market_cap_history.csv 路径")
    parser.add_argument("--auto-cap", type=Path, default=AUTO_CAP, help="auto_float_cap.csv 路径")
    parser.add_argument("--skip-capture", action="store_true", help="跳过阶段 A 分母抓取")
    parser.add_argument("--skip-synthesize", action="store_true", help="跳过阶段 B ETF 合成")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    return run(
        snapshot_path=args.snapshot,
        html_path=args.output,
        history_path=args.market_history,
        auto_cap_path=args.auto_cap,
        skip_capture=args.skip_capture,
        skip_synthesize=args.skip_synthesize,
    )


if __name__ == "__main__":
    raise SystemExit(main())
