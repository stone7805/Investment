#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""仅增量获取四只沪深300ETF的同日交易所清算份额、单位净值及指数点位。"""
from __future__ import annotations

from datetime import datetime
import io
import logging
import math
import time
import warnings

import pandas as pd
import requests

CODES = ("510300", "510310", "510330", "159919")
INDEX_URL = "https://www.csindex.com.cn/csindex-home/perf/index-perf"
SSE_URL = "https://query.sse.com.cn/commonQuery.do"
SZSE_URL = "https://www.szse.cn/api/report/ShowReport"
SZSE_REFERER = "https://www.szse.cn/market/fund/volume/etf/index.html"
NAV_URL = "https://api.fund.eastmoney.com/f10/lsjz"
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
LOG = logging.getLogger("etf-risk")


def date_text(raw: object) -> str:
    value = str(raw).strip()[:10]
    for fmt in ("%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(value, fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    raise ValueError("数据源返回了无效交易日期")


def positive(raw: object, description: str) -> float:
    try:
        value = float(str(raw).replace(",", ""))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{description} 不是有效数值") from exc
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{description} 不是有限正数")
    return value


def get_json(session: requests.Session, url: str, params: dict, referer: str) -> dict:
    for trial in range(3):
        try:
            response = session.get(url, params=params, headers={"Referer": referer}, timeout=25)
            response.raise_for_status()
            result = response.json()
            if not isinstance(result, dict):
                raise ValueError("响应非JSON对象")
            return result
        except (requests.RequestException, ValueError):
            if trial == 2:
                raise RuntimeError(f"数据源访问或结构错误：{url}（不记录请求参数）") from None
            time.sleep(trial + 1)
    raise AssertionError("unreachable")


def fetch_index(session: requests.Session, start: str, end: str) -> list[tuple[str, float]]:
    obj = get_json(session, INDEX_URL, {"indexCode": "000300", "startDate": start.replace("-", ""),
                                        "endDate": end.replace("-", "")}, "https://www.csindex.com.cn/")
    if str(obj.get("code")) != "200" or not isinstance(obj.get("data"), list):
        raise ValueError("中证指数行情响应异常")
    out = {}
    for raw in obj["data"]:
        if raw.get("indexCode") != "000300":
            raise ValueError("中证指数返回非000300代码")
        d = date_text(raw.get("tradeDate"))
        if start <= d <= end:
            if d in out:
                raise ValueError(f"中证指数重复交易日：{d}")
            out[d] = positive(raw.get("close"), "沪深300收盘点位")
    return sorted(out.items())


def fetch_shares_sse(session: requests.Session, dates: list[str], pause: float) -> dict:
    result = {}
    for i, d in enumerate(dates, 1):
        obj = get_json(session, SSE_URL, {"isPagination": "true", "pageHelp.pageSize": "10000",
                                          "pageHelp.pageNo": "1", "pageHelp.beginPage": "1",
                                          "pageHelp.cacheSize": "1", "pageHelp.endPage": "1",
                                          "sqlId": "COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L",
                                          "STAT_DATE": d}, "https://www.sse.com.cn/")
        raw = obj.get("result")
        if not isinstance(raw, list) or not raw:
            raise ValueError(f"上交所 {d} 份额报表为空")
        page = obj.get("pageHelp") or {}
        total = page.get("total") or page.get("totalSize")
        if total is not None and int(total) > len(raw):
            raise ValueError(f"上交所 {d} 份额报表分页未完整")
        by_code = {str(x.get("SEC_CODE")): x for x in raw if isinstance(x, dict)}
        if len(by_code) != len(raw):
            raise ValueError(f"上交所 {d} 报表包含重复证券代码")
        for code in CODES[:3]:
            item = by_code.get(code)
            if item is None:
                raise ValueError(f"上交所 {d} {code} 清算份额缺失")
            if date_text(item.get("STAT_DATE")) != d:
                raise ValueError(f"上交所 {d} {code} 清算份额日期不符（返回 {item.get('STAT_DATE')}）")
            result[(d, code)] = positive(item.get("TOT_VOL"), f"{d} {code} 万份") * 10_000
        LOG.info("上交所份额进度 %d/%d：%s", i, len(dates), d)
        time.sleep(pause)
    return result


def fetch_shares_szse(start: str, end: str, session: requests.Session | None = None) -> dict:
    raw = None
    own_session = session is None
    req_session = session or requests.Session()
    if own_session:
        req_session.headers.update(HEADERS)
    params = {
        "SHOWTYPE": "xlsx",
        "CATALOGID": "scsj_fund_jjgm",
        "TABKEY": "tab1",
        "txtStart": start,
        "txtEnd": end,
        "jjlb": "ETF",
        "txtDm": "159919",
    }
    direct_err: Exception | None = None
    for trial in range(3):
        try:
            resp = req_session.get(SZSE_URL, params=params, headers={"Referer": SZSE_REFERER}, timeout=25)
            resp.raise_for_status()
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                raw = pd.read_excel(io.BytesIO(resp.content), engine="openpyxl")
            break
        except (requests.RequestException, ValueError, OSError) as exc:
            direct_err = exc
            if trial < 2:
                time.sleep(trial + 1)
    if raw is None:
        LOG.warning("深交所直连筛选请求失败（%s），回退 AKShare 全量表", direct_err)
        import akshare as ak
        raw = ak.fund_scale_daily_szse(start_date=start.replace("-", ""),
                                       end_date=end.replace("-", ""), symbol="ETF")
    raw = raw.dropna(how="all")
    if raw.empty:
        raise ValueError("深交所基金规模报表为空")
    raw = raw.rename(columns={"基金规模(份)": "基金份额"})
    if not {"日期", "基金代码", "基金份额"}.issubset(raw.columns):
        raise ValueError(f"深交所基金规模报表字段变更：{list(raw.columns)}")
    code_series = pd.to_numeric(raw["基金代码"], errors="coerce")
    raw = raw[code_series.notna()].copy()
    raw["基金代码"] = code_series[code_series.notna()].astype(int).astype(str).str.zfill(6)
    result = {}
    for _, item in raw[raw["基金代码"] == "159919"].iterrows():
        d = date_text(item["日期"])
        if start <= d <= end:
            key = (d, "159919")
            if key in result:
                raise ValueError(f"深交所 {d} 159919份额重复")
            # 深交所“基金规模(份)”已经是份，不再乘10000。
            result[key] = positive(item["基金份额"], f"{d} 159919份")
    return result


def fetch_nav(session: requests.Session, code: str, start: str, end: str, pause: float) -> dict:
    params = {"fundCode": code, "pageIndex": 1, "pageSize": 100,
              "startDate": start, "endDate": end}
    result = {}
    page = 1
    while True:
        params["pageIndex"] = page
        obj = get_json(session, NAV_URL, params, "https://fundf10.eastmoney.com/")
        data = obj.get("Data")
        if obj.get("ErrCode") != 0 or not isinstance(data, dict):
            raise ValueError(f"天天基金 {code} 净值响应异常")
        batch = data.get("LSJZList")
        count = data.get("TotalCount", obj.get("TotalCount"))
        if not isinstance(batch, list) or count is None:
            raise ValueError(f"天天基金 {code} 分页元数据缺失")
        for item in batch:
            d = date_text(item.get("FSRQ"))
            if start <= d <= end:
                if d in result:
                    raise ValueError(f"天天基金 {code} {d} 单位净值重复")
                result[d] = positive(item.get("DWJZ"), f"{d} {code} 单位净值")
        if len(result) >= int(count):
            break
        if not batch or page >= int(count):
            raise ValueError(f"天天基金 {code} 返回记录不足")
        page += 1
        time.sleep(pause)
    if len(result) != int(count):
        raise ValueError(f"天天基金 {code} 返回数量与总量不符")
    LOG.info("天天基金 %s：%d日净值", code, len(result))
    return result


def fetch_etf_assets(start: str, end: str, *, pause: float = .5) -> list[dict]:
    if start > end:
        return []
    session = requests.Session()
    session.headers.update(HEADERS)
    index = fetch_index(session, start, end)
    if not index:
        return []
    if len(index) > 15:
        raise ValueError("单次补数超过15个交易日，请人工检查断档后分批补齐")
    dates = [d for d, _ in index]
    shares = fetch_shares_sse(session, dates, pause)
    shares.update(fetch_shares_szse(dates[0], dates[-1], session=session))
    if set(shares) != {(d, code) for d in dates for code in CODES}:
        raise ValueError("四只ETF清算份额日期与指数交易日不完全一致，不发布")
    nav = {code: fetch_nav(session, code, dates[0], dates[-1], pause) for code in CODES}
    if any(set(nav[code]) != set(dates) for code in CODES):
        raise ValueError("四只基金单位净值日期与指数交易日不完全一致，不发布")
    rows = []
    for d, close in index:
        values = []
        for code in CODES:
            if (d, code) not in shares or d not in nav[code]:
                raise ValueError(f"{d} {code} 同日份额或单位净值缺失，不发布")
            values.append(shares[(d, code)] * nav[code][d])
        row = {"date": d, "csi300_close": close}
        row.update({f"aum_{code}_yuan": value for code, value in zip(CODES, values)})
        row["complete_fund_count"] = 4
        row["total_aum_yuan"] = math.fsum(values)
        rows.append(row)
    return rows
