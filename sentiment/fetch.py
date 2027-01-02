#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""恐慌贪心指标：每日收盘后抓取同花顺连涨/连跌快照，幂等追加 sentiment/snapshot.csv。

口径说明
--------
- 主源：akshare stock_rank_lxsz_ths() / stock_rank_lxxd_ths()（同花顺技术选股当日快照）。
  按“连涨天数/连跌天数”列分档计数：恰 3 / 4 / 5 天各一档；“3 天及以上”= 天数>=3 的全部行
  （含 6 天以上尾部），因此合计恒 >= 三档之和，不得按相等断言。
- 分母 total：优先取东方财富实时 A 股列表 ak.stock_zh_a_spot_em() 的行数（沪深京全部 A 股，
  含停牌与上市新股）；失败时回退为 max(历史快照 total, 当日两榜去重股票数的下界估计)，
  并在日志中写明所用口径。占比 = 家数 / total * 100，保留两位小数。
- 上证指数 sh：ak.index_zh_a_hist(symbol="000001") 一次拉全区间，回填所有 sh 为空的历史日期；
  失败再试 ak.stock_zh_index_daily(symbol="sh000001")。限速 sleep。
- 备选源 --source legu：乐咕 market-style 接口，token=当日日期 ISO 字符串的 MD5
  （与 akshare get_token_lg 同源实现）。字段名以线上为准，解析失败视为该源失败。
- 安全语义：非交易日 / 未到收盘时间 → 打印提示后退出码 0，不修改快照；
  全部数据源失败 → 打印警告后退出码 0（不阻断全站部署），不修改快照；
  成功 → 原子写回（临时文件 + os.replace）。同日重跑覆盖该行，不产生重复。
"""
from __future__ import annotations

import argparse
import hashlib
import logging
import math
import os
from pathlib import Path
import tempfile
import time
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pandas as pd

LOG = logging.getLogger("sentiment-fetch")
COLUMNS = ["date", "total", "up3", "up4", "up5", "up3p",
           "dn3", "dn4", "dn5", "dn3p", "sh"]
BJ = ZoneInfo("Asia/Shanghai")
CLOSE_HOUR, CLOSE_MINUTE = 15, 5  # 北京时间 15:05 之后才允许抓当日快照


# ---------- 纯函数（可离线单测） ----------

def bucket_counts(frame: pd.DataFrame, days_col: str) -> dict:
    """对连涨/连跌天数列分档计数：恰 3/4/5 天与 >=3 天合计（含 6 天以上尾部）。"""
    if days_col not in frame.columns:
        raise ValueError(f"快照缺少列：{days_col}")
    if frame.empty:
        raise ValueError(f"快照表格为空（{days_col}）")
    days = pd.to_numeric(frame[days_col], errors="coerce").dropna().astype(int)
    if days.empty:
        raise ValueError(f"快照列 {days_col} 不含有效整数天数")
    return {
        "n3": int((days == 3).sum()),
        "n4": int((days == 4).sum()),
        "n5": int((days == 5).sum()),
        "n3p_count": int((days >= 3).sum()),
    }


def make_row(day: str, total: int, up: dict, dn: dict, sh: float | None) -> dict:
    """由分档计数生成一行快照；占比保留两位小数，合计>=分项和。"""
    if total <= 0:
        raise ValueError("当日A股总数必须为正")
    pct = lambda n: round(100.0 * n / total, 2)
    row = {
        "date": day, "total": int(total),
        "up3": up["n3"], "up4": up["n4"], "up5": up["n5"], "up3p": pct(up["n3p_count"]),
        "dn3": dn["n3"], "dn4": dn["n4"], "dn5": dn["n5"], "dn3p": pct(dn["n3p_count"]),
        "sh": round(float(sh), 2) if sh is not None else "",
    }
    for key, cnt in (("up3p", up["n3p_count"]), ("dn3p", dn["n3p_count"])):
        parts = row[key[:2] + "3"] + row[key[:2] + "4"] + row[key[:2] + "5"]
        if cnt < parts:
            raise ValueError(f"{key} 合计小于分项之和，源数据异常")
    return row


def append_row(csv_path: Path, row: dict) -> str:
    """幂等追加：同日期覆盖、否则按日期有序插入；原子写回。返回 'replaced'/'appended'。"""
    rows: list[dict] = []
    if csv_path.exists():
        rows = read_rows(csv_path)
    action = "appended"
    for i, old in enumerate(rows):
        if old["date"] == row["date"]:
            merged = dict(old)
            merged.update({k: v for k, v in row.items() if v != ""})
            if row.get("sh") in ("", None) and old.get("sh"):
                merged["sh"] = old["sh"]  # 新行无指数时保留旧回填值
            rows[i] = merged
            action = "replaced"
            break
    else:
        if rows and row["date"] <= rows[-1]["date"]:
            raise ValueError(f"新日期 {row['date']} 不晚于快照末日 {rows[-1]['date']}，拒绝乱序追加")
        rows.append(row)
    atomic_write_rows(csv_path, rows)
    return action


def read_rows(csv_path: Path) -> list[dict]:
    df = pd.read_csv(csv_path, dtype=str, keep_default_na=False, encoding="utf-8-sig")
    missing = set(COLUMNS) - set(df.columns)
    if missing:
        raise ValueError(f"快照缺少列：{sorted(missing)}")
    return df[COLUMNS].to_dict("records")


def atomic_write_rows(csv_path: Path, rows: list[dict]) -> None:
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(csv_path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            import csv as _csv
            w = _csv.DictWriter(f, fieldnames=COLUMNS, lineterminator="\n")
            w.writeheader()
            w.writerows(rows)
        os.chmod(tmp, 0o644)
        os.replace(tmp, csv_path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def backfill_sh(rows: list[dict], closes: dict[str, float]) -> int:
    """用 {date: close} 回填所有 sh 为空的行，返回回填条数。"""
    n = 0
    for r in rows:
        if (r.get("sh") in ("", None)) and r["date"] in closes:
            r["sh"] = f"{closes[r['date']]:.2f}"
            n += 1
    return n


def legu_token(day: date | None = None) -> str:
    """乐咕 token：当日日期 ISO 字符串的 MD5（与 akshare get_token_lg 同源）。"""
    day = day or datetime.now(BJ).date()
    return hashlib.md5(day.isoformat().encode("utf-8")).hexdigest()


# ---------- 网络部分（CI 运行；本地仅语法检查/单测 mock） ----------

def _hard_timeout(seconds: float):
    """Windows 兼容的硬超时装饰器：守护线程执行，超时抛 TimeoutError。
    防止 akshare/requests 内部无限重试导致 CI 步骤挂死。"""
    import functools
    import threading

    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*a, **kw):
            box = {}

            def work():
                try:
                    box["v"] = fn(*a, **kw)
                except BaseException as exc:  # noqa: BLE001
                    box["e"] = exc

            t = threading.Thread(target=work, daemon=True)
            t.start()
            t.join(seconds)
            if t.is_alive():
                raise TimeoutError(f"{fn.__name__} 超过 {seconds:.0f}s 未返回（网络挂起），放弃")
            if "e" in box:
                raise box["e"]
            return box["v"]

        return wrapper

    return deco


def _make_ths_v_generator():
    """使用 akshare 内置 ths.js + py_mini_racer 生成同花顺所需的 hexin-v (v cookie)。"""
    import py_mini_racer
    from akshare.datasets import get_ths_js

    js_path = get_ths_js("ths.js")
    with open(js_path, encoding="utf-8") as f:
        js_content = f.read()
    ctx = py_mini_racer.MiniRacer()
    ctx.eval(js_content)
    return lambda: str(ctx.call("v"))


def fetch_ths_direct() -> tuple[dict, dict]:
    """同花顺 HTTPS 分页直连：用 akshare 内置 ths.js 生成每页 v cookie，
    使用新版 /ajax/1/ 路径（已移除下线的 /free/1/ 参数），失败时自动回退整页 HTML。"""
    import io
    import re
    import requests

    next_v = None
    try:
        next_v = _make_ths_v_generator()
    except Exception as exc:
        LOG.warning("ths.js 签名器初始化失败（%s），将尝试仅用会话 cookie 请求", exc)

    sess = requests.Session()
    sess.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    })

    def fetch_page(kind: str, page: int, referer: str) -> tuple[str, pd.DataFrame]:
        urls = [
            f"https://data.10jqka.com.cn/rank/{kind}/field/lxts/order/desc/page/{page}/ajax/1/",
            f"https://data.10jqka.com.cn/rank/{kind}/page/{page}/" if page > 1 else referer,
        ]
        last_err = None
        for idx, url in enumerate(urls):
            headers = {"Referer": referer}
            if idx == 0:
                headers["X-Requested-With"] = "XMLHttpRequest"
            if next_v is not None:
                headers["Cookie"] = f"v={next_v()}"
            try:
                r = sess.get(url, headers=headers, timeout=(10, 20))
                status = getattr(r, "status_code", 200)
                raw = getattr(r, "content", None)
                html = (raw.decode("gb18030", errors="replace")
                        if isinstance(raw, (bytes, bytearray)) else r.text)
                snippet = " ".join(html[:140].split())
                if status >= 400:
                    last_err = f"HTTP {status}(body={snippet!r})"
                    continue
                dfs = pd.read_html(io.StringIO(html), converters={"股票代码": str})
                if not dfs:
                    last_err = f"无表格(HTTP {status}, body={snippet!r})"
                    continue
                return html, dfs[0]
            except Exception as exc:
                last_err = str(exc)
        raise ValueError(f"{kind} 第{page}页抓取失败：{last_err}")

    def grab(kind: str, days_col: str) -> dict:
        referer = f"https://data.10jqka.com.cn/rank/{kind}/"
        frames = []
        page, total_page = 1, 1
        page_info_found = False
        stopped_below_3 = False
        while page <= total_page:
            html, df = fetch_page(kind, page, referer)
            if page == 1:
                m = re.search(r'class="page_info"[^>]*>\s*\d+\s*/\s*(\d+)', html)
                if m:
                    total_page = int(m.group(1))
                    page_info_found = True
            frames.append(df)
            if days_col in df.columns:
                vals = pd.to_numeric(df[days_col], errors="coerce").dropna()
                if not vals.empty and int(vals.min()) < 3:
                    stopped_below_3 = True
                    break
            page += 1
            if page <= total_page:
                time.sleep(0.6)
        if not page_info_found and not stopped_below_3:
            raise ValueError(f"{kind} 缺少 page_info 分页信息且首页最小天数>=3，疑似改版截断")
        frame = pd.concat(frames, ignore_index=True)
        if "股票代码" in frame.columns:
            frame = frame.drop_duplicates(subset=["股票代码"], keep="first")
        counts = bucket_counts(frame, days_col)
        LOG.info("同花顺 %s：共 %d 页（抓取 %d 页），去重 %d 行，>=3天=%d",
                 kind, total_page, len(frames), len(frame), counts["n3p_count"])
        return counts

    up = grab("lxsz", "连涨天数")
    time.sleep(2)
    dn = grab("lxxd", "连跌天数")
    return up, dn


def fetch_ths_snapshot() -> tuple[dict, dict]:
    """主源：先试 HTTPS+新版路径直连（300s硬超时），失败降级 akshare 封装（300s硬超时）。
    akshare 内部用 http:// 与已下线的 /free/1/ 路径会被同花顺返回 400，
    降级前自动升级为 https、去掉 /free/1/ 并修正 gb18030 编码。"""
    direct_exc = None
    try:
        return _hard_timeout(300)(fetch_ths_direct)()
    except Exception as exc:
        direct_exc = exc
        LOG.warning("同花顺直连失败：%s；降级 akshare 封装", exc)

    def via_akshare():
        import requests as _rq
        _orig = _rq.sessions.Session.request

        def _https_patch(self, method, url, *a, **kw):
            if isinstance(url, str) and "data.10jqka.com.cn" in url:
                if url.startswith("http://"):
                    url = "https://" + url[len("http://"):]
                url = url.replace("/ajax/1/free/1/", "/ajax/1/")
            kw.setdefault("timeout", 30)
            resp = _orig(self, method, url, *a, **kw)
            if (isinstance(url, str) and "10jqka.com.cn" in url
                    and (resp.encoding or "").lower() in ("", "iso-8859-1", "latin-1")):
                resp.encoding = "gb18030"
            return resp

        _rq.sessions.Session.request = _https_patch
        try:
            import akshare as ak
            up_df = ak.stock_rank_lxsz_ths()
            time.sleep(3)
            dn_df = ak.stock_rank_lxxd_ths()
            return bucket_counts(up_df, "连涨天数"), bucket_counts(dn_df, "连跌天数")
        finally:
            _rq.sessions.Session.request = _orig

    try:
        return _hard_timeout(300)(via_akshare)()
    except Exception as ak_exc:
        raise RuntimeError(f"direct={direct_exc}; akshare={ak_exc}") from ak_exc


def fetch_total_a() -> tuple[int, str]:
    """当日全部A股总数：优先新浪单次计数接口（稳定不限流），失败降级东财实时列表。"""
    def sina_count():
        import re
        import requests
        url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/"
               "json_v2.php/Market_Center.getHQNodeStockCount?node=hs_a")
        r = requests.get(url, timeout=(10, 20), headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        })
        r.raise_for_status()
        m = re.search(r"(\d+)", r.text)
        if not m:
            raise ValueError(f"新浪A股计数返回无法解析：{r.text[:80]!r}")
        n = int(m.group(1))
        if n < 4000:
            raise ValueError(f"新浪A股计数仅 {n} 家，疑似不完整")
        return n, "新浪沪深京A股总数(getHQNodeStockCount?node=hs_a)"

    try:
        return _hard_timeout(30)(sina_count)()
    except Exception as exc:
        LOG.warning("新浪A股计数失败：%s；降级东方财富实时列表", exc)

    def em_count():
        import akshare as ak
        spot = ak.stock_zh_a_spot_em()
        n = int(len(spot))
        if n < 4000:
            raise ValueError(f"东财实时列表仅 {n} 行，疑似不完整")
        return n, "东方财富实时A股列表行数(stock_zh_a_spot_em)"

    return _hard_timeout(90)(em_count)()


def fetch_sh_closes(start: str, end: str) -> dict[str, float]:
    """上证指数收盘价（不复权）：优先腾讯K线分页直连（requests带超时），失败降级akshare。"""
    from datetime import timedelta
    import re
    import requests

    def tencent():
        cur_end = date.fromisoformat(end)
        start_d = date.fromisoformat(start)
        closes: dict[str, float] = {}
        prev_earliest: str | None = None
        for page_idx in range(40):
            url = ("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
                   f"?param=sh000001,day,{start},{cur_end.isoformat()},800,")
            r = requests.get(url, timeout=(10, 20),
                             headers={"User-Agent": "Mozilla/5.0"})
            r.raise_for_status()
            page_rows: list[tuple[str, float]] = []
            try:
                payload = r.json()
                node = ((payload.get("data") or {}).get("sh000001") or {}) if isinstance(payload, dict) else {}
                klines = node.get("day") or node.get("qfqday") or []
                for bar in klines:
                    if isinstance(bar, (list, tuple)) and len(bar) >= 3:
                        d_str = str(bar[0])[:10]
                        c_val = float(bar[2])
                        if start <= d_str <= end and math.isfinite(c_val) and c_val > 0:
                            page_rows.append((d_str, c_val))
            except ValueError:
                matched = re.findall(
                    r'\["(20\d\d-\d\d-\d\d)","([\d.]+)","([\d.]+)","([\d.]+)","([\d.]+)"',
                    r.text)
                for d_str, _o, c_str, _h, _l in matched:
                    if start <= d_str <= end:
                        page_rows.append((d_str, float(c_str)))
            if not page_rows:
                break
            for d_str, c_val in page_rows:
                closes[d_str] = c_val
            earliest = min(d_str for d_str, _ in page_rows)
            if earliest <= start or (prev_earliest is not None and earliest >= prev_earliest):
                break
            prev_earliest = earliest
            cur_end = date.fromisoformat(earliest) - timedelta(days=1)
            if cur_end < start_d:
                break
            if page_idx >= 0:
                time.sleep(0.35)
        if not closes:
            raise ValueError("腾讯K线接口无数据")
        return closes

    try:
        return _hard_timeout(90)(tencent)()
    except Exception as exc:
        LOG.warning("腾讯K线失败：%s；改用 akshare", exc)

    def via_akshare():
        import akshare as ak
        try:
            hist = ak.index_zh_a_hist(symbol="000001", period="daily",
                                      start_date=start.replace("-", ""),
                                      end_date=end.replace("-", ""))
            if hist is None or hist.empty:
                raise ValueError("index_zh_a_hist 返回空表")
            dates = pd.to_datetime(hist["日期"]).dt.strftime("%Y-%m-%d")
            out = {d: c for d, c in zip(dates, pd.to_numeric(hist["收盘"]).astype(float))
                   if start <= d <= end and math.isfinite(c) and c > 0}
            if not out:
                raise ValueError("index_zh_a_hist 区间内无有效收盘价")
            return out
        except Exception as exc:
            LOG.warning("index_zh_a_hist 失败：%s；改用 stock_zh_index_daily", exc)
            time.sleep(5)
            daily = ak.stock_zh_index_daily(symbol="sh000001")
            if daily is None or daily.empty:
                raise ValueError("stock_zh_index_daily 返回空表")
            dates = pd.to_datetime(daily["date"]).dt.strftime("%Y-%m-%d")
            closes = pd.to_numeric(daily["close"]).astype(float)
            out = {d: c for d, c in zip(dates, closes)
                   if start <= d <= end and math.isfinite(c) and c > 0}
            if not out:
                raise ValueError("stock_zh_index_daily 区间内无有效收盘价")
            return out

    return _hard_timeout(120)(via_akshare)()


def fetch_legu_snapshot() -> tuple[dict, dict, int | None]:
    """备选：乐咕 market-style 接口（需 indexCode=1 及 CSRF/Cookie）。
    注意：乐咕匿名访问（非VIP）会隐藏最近数个交易日指标，遇到隐藏尾部直接报错放弃。硬超时60s。"""
    def work():
        import re
        import requests
        token = legu_token()
        page_url = "https://legulegu.com/stockdata/market-style?indexCode=1"
        url = "https://legulegu.com/api/stock-data/market-style"
        sess = requests.Session()
        sess.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "Referer": page_url,
        })
        try:
            page = sess.get(page_url, timeout=20)
            if page.ok:
                m_csrf = re.search(r'<meta[^>]+name=["\']_csrf["\'][^>]+content=["\']([^"\']+)["\']', page.text)
                if m_csrf:
                    sess.headers["X-CSRF-Token"] = m_csrf.group(1)
        except Exception as exc:
            LOG.warning("乐咕页面预热/CSRF获取失败（%s），继续直连", exc)

        r = sess.get(url, params={"indexCode": 1, "token": token}, timeout=20)
        r.raise_for_status()
        data = r.json()
        if isinstance(data, dict) and "marketStyleChartResponses" in data:
            items = data.get("marketStyleChartResponses") or []
            if not items:
                raise ValueError("乐咕 marketStyleChartResponses 为空")
            last = items[-1]
            if not isinstance(last, dict) or last.get("rise3DaysRate") is None:
                hidden = sum(1 for x in items if not isinstance(x, dict) or x.get("rise3DaysRate") is None)
                raise ValueError(f"乐咕非VIP隐藏最近{hidden}个交易日（末日{last.get('tradeDate') if isinstance(last, dict) else '?'}无数值）")
            raise ValueError("乐咕接口仅返回累计比例不含分档家数，不用于替代同花顺日快照")
        items = data.get("data") or data.get("list") or []
        if not items:
            raise ValueError(f"乐咕接口无数据(keys={list(data.keys())[:8] if isinstance(data, dict) else type(data).__name__})")
        last = items[-1] if isinstance(items, list) else items
        up = {"n3": int(last["up3"]), "n4": int(last["up4"]),
              "n5": int(last["up5"]), "n3p_count": int(last["up3plus"])}
        dn = {"n3": int(last["down3"]), "n4": int(last["down4"]),
              "n5": int(last["down5"]), "n3p_count": int(last["down3plus"])}
        total = int(last["total"]) if "total" in last else None
        return up, dn, total

    return _hard_timeout(60)(work)()


def run(csv_path: Path, source: str = "ths", force: bool = False,
        now: datetime | None = None, *, emit_ci_annotation: bool = False) -> int:
    now = now or datetime.now(BJ)
    today = now.date()
    if not force:
        if today.weekday() >= 5:
            LOG.info("今日为周末（%s），非交易日，跳过。", today)
            return 0
        if (now.hour, now.minute) < (CLOSE_HOUR, CLOSE_MINUTE):
            LOG.info("北京时间 %s 尚未收盘（需 15:05 后），跳过。", now.strftime("%H:%M"))
            return 0
    day = today.isoformat()
    up = dn = None
    total = None
    total_note = ""
    errs: list[str] = []
    try:
        if source == "legu":
            up, dn, total = fetch_legu_snapshot()
            total_note = "乐咕接口total字段"
        else:
            up, dn = fetch_ths_snapshot()
    except Exception as exc:
        errs.append(f"primary({source}): {exc}")
        LOG.warning("主源(%s)失败：%s", source, exc)
        if source != "legu":
            try:
                time.sleep(5)
                up, dn, total = fetch_legu_snapshot()
                total_note = "乐咕接口total字段(备选)"
            except Exception as exc2:
                errs.append(f"fallback(legu): {exc2}")
                LOG.warning("备选源 legu 也失败：%s", exc2)
    if up is None or dn is None:
        LOG.warning("全部数据源失败：不修改快照。")
        if os.environ.get("GITHUB_ACTIONS") == "true":
            # CI 中显式失败（步骤 continue-on-error 兜底，不阻断全站），
            # 让 Actions 页面可见警示与具体报错，避免静默缺数。
            if emit_ci_annotation:
                diag = " ; ".join(" ".join(e.split()) for e in errs)[:600]
                print(f"::warning title=恐慌贪心抓取诊断::{diag}", flush=True)
            LOG.error("CI 环境：以非零退出码标记本次抓取失败。")
            return 1
        return 0
    if total is None:
        try:
            total, total_note = fetch_total_a()
        except Exception as exc:
            LOG.warning("A股总数获取失败：%s；回退用历史末日 total（口径：沿用上一交易日A股总数）", exc)
            rows = read_rows(csv_path) if csv_path.exists() else []
            if not rows:
                LOG.warning("无历史 total 可回退，放弃本次写入。")
                return 0
            total = int(rows[-1]["total"])
            total_note = "回退：沿用快照末日A股总数"
    LOG.info("分母口径：%s，total=%d", total_note, total)
    sh = None
    try:
        time.sleep(3)
        closes = fetch_sh_closes("2024-01-01", day)
        sh = closes.get(day)
    except Exception as exc:
        LOG.warning("上证指数获取失败：%s", exc)
        closes = {}
    if not force:
        if not closes:
            LOG.warning("无法获取上证指数以核验 %s 是否为交易日：放弃本次写入，防止休市日误写。", day)
            if os.environ.get("GITHUB_ACTIONS") == "true":
                if emit_ci_annotation:
                    print(f"::warning title=恐慌贪心交易日核验失败::上证指数获取失败，无法确认 {day} 是否开市，未修改快照", flush=True)
                return 1
            return 0
        if day not in closes:
            LOG.info("上证指数历史已获取（末日 %s），但不含今日 %s，疑似法定休市日，跳过写入。",
                     max(closes), day)
            return 0
    row = make_row(day, total, up, dn, sh)
    rows = read_rows(csv_path) if csv_path.exists() else []
    n = backfill_sh(rows, closes)
    if n:
        LOG.info("回填历史上证指数 %d 条", n)
    # 合并历史回填与当日幂等追加为单次原子写回，避免双写盘半更新状态
    action = "appended"
    for i, old in enumerate(rows):
        if old["date"] == row["date"]:
            merged = dict(old)
            merged.update({k: v for k, v in row.items() if v != ""})
            if row.get("sh") in ("", None) and old.get("sh"):
                merged["sh"] = old["sh"]
            rows[i] = merged
            action = "replaced"
            break
    else:
        if rows and row["date"] <= rows[-1]["date"]:
            raise ValueError(f"新日期 {row['date']} 不晚于快照末日 {rows[-1]['date']}，拒绝乱序追加")
        rows.append(row)
    atomic_write_rows(csv_path, rows)
    LOG.info("快照已%s：%s up3p=%.2f%% dn3p=%.2f%%", action, day, row["up3p"], row["dn3p"])
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="恐慌贪心指标每日快照抓取")
    parser.add_argument("--csv", type=Path,
                        default=Path(__file__).resolve().parent / "snapshot.csv")
    parser.add_argument("--source", choices=["ths", "legu"], default="ths")
    parser.add_argument("--force", action="store_true",
                        help="跳过交易日/收盘时间检查（调试用）")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    try:
        return run(args.csv, source=args.source, force=args.force, emit_ci_annotation=True)
    except Exception:
        LOG.exception("抓取异常：不修改快照")
        return 1 if os.environ.get("GITHUB_ACTIONS") == "true" else 0


if __name__ == "__main__":
    raise SystemExit(main())