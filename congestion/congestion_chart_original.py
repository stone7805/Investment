#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
大盘拥挤度 × 指数 双轴曲线生成器
===================================================================

指标定义（来源：乐咕乐股 https://legulegu.com/stockdata/ashares-congestion ）：

    拥挤度 = 成交额排名前 5% 个股的成交额 ÷ 全部 A 股成交额

    用于观察市场交易集中度 / 微观结构健康度：
      - 拥挤度 < 40%          交易分散，微观结构健康（正常状态）
      - 拥挤度 40% ~ 50%      交易集中度上升，需关注局部过热
      - 拥挤度 > 50%（警戒线） 结构拥挤风险提示，历史样本曾出现反转或风格切换，
                              但该指标不能单独作为顶部或择时信号

本程序功能：
  1. 自动从乐咕乐股获取「大盘拥挤度」历史数据（含 token + cookie/CSRF 会话鉴权）；
  2. 左竖轴：拥挤度（默认 5 日均线）+ 50% 警戒线；
  3. 右竖轴：可自由切换的指数（默认上证指数，支持深证成指 / 创业板指 / 沪深300 等）；
  4. 时间段可选：--years N（近 N 年）或 --start/--end（自定义起止日期）；
  5. 全程写日志（文件 + 控制台），便于排查问题；
  6. 顺带把合并后的数据导出为 CSV。

依赖：
  - 仅需要第三方库 matplotlib（及其自带依赖 numpy）。
  - 其余均使用 Python 标准库（urllib / hashlib / logging / argparse 等）。

安装： pip install matplotlib

示例：
  python congestion_chart.py
  python congestion_chart.py --index 创业板指 --years 3
  python congestion_chart.py --index 深证成指 --start 2021-01-01 --end 2024-12-31
  python congestion_chart.py --index 000905.SH --years 5 --ma 10 --warn 45
"""

import argparse
import csv
import hashlib
import json
import logging
import os
import re
import sys
import time
from datetime import date, datetime, timedelta
from http.cookiejar import CookieJar
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest

log = logging.getLogger("congestion")

# 通用浏览器 UA
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

# 乐咕乐股页面与接口
LEGU_PAGE_URL = "https://legulegu.com/stockdata/ashares-congestion"
LEGU_API_URL = "https://legulegu.com/api/stockdata/ashares-congestion"

# 东方财富指数 K 线接口
EM_KLINE_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"

# 常用指数预设：名称 -> (东方财富 secid, 标准代码)
INDEX_PRESETS = {
    "上证指数": ("1.000001", "000001.SH"),
    "深证成指": ("0.399001", "399001.SZ"),
    "创业板指": ("0.399006", "399006.SZ"),
    "沪深300":  ("1.000300", "000300.SH"),
    "中证500":  ("1.000905", "000905.SH"),
    "中证1000": ("1.000852", "000852.SH"),
    "上证50":   ("1.000016", "000016.SH"),
    "科创50":   ("1.000688", "000688.SH"),
}


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def parse_date_str(s):
    """把日期字符串统一成 'YYYY-MM-DD'。支持 ISO、时间戳(秒/毫秒) 等。"""
    s = str(s).strip()
    if not s:
        return None
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        return "%s-%s-%s" % (m.group(1), m.group(2), m.group(3))
    if s.isdigit():
        n = int(s)
        if n > 1e12:          # 毫秒时间戳
            n //= 1000
        try:
            return datetime.fromtimestamp(n).strftime("%Y-%m-%d")
        except (OSError, OverflowError, ValueError):
            return None
    return s[:10] if len(s) >= 10 else None


def moving_average(values, window):
    """简单移动平均。前 window-1 个位置为 None。"""
    window = max(1, int(window))
    out = [None] * len(values)
    acc = 0.0
    for i, v in enumerate(values):
        acc += v
        if i >= window:
            acc -= values[i - window]
        if i >= window - 1:
            out[i] = acc / window
    return out


def _to_float(v):
    """把可能带千分位逗号、百分号的数值字符串转成 float；失败返回 None。"""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(",", "").replace("%", "").replace(" ", "")
    if not s or s.lower() in ("nan", "null", "none", "-", "--"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def normalize_congestion(values):
    """
    拥挤度可能是百分比(如 45.46) 也可能是小数(如 0.4546)，甚至两者混排。
    逐点归一化：<= 1.5 视为小数 ×100；否则视为百分比保留。
    返回 (归一化后的值列表, 是否做过缩放)。
    """
    out = []
    scaled = False
    for v in values:
        f = float(v)
        if 0.0 <= f <= 1.5:
            out.append(f * 100.0)
            scaled = True
        else:
            out.append(f)
    if scaled:
        log.info("检测到拥挤度含小数，已逐点 ×100 归一化为百分比")
    return out, scaled


def resolve_secid(arg):
    """把用户输入的指数名/代码解析为东方财富 secid。返回 (secid, 标准代码, 显示名)。"""
    if arg in INDEX_PRESETS:
        secid, code = INDEX_PRESETS[arg]
        return secid, code, arg
    a = arg.strip()
    if re.match(r"^[01]\.\d{6}$", a):          # 已经是 secid，如 1.000001
        code = a.split(".")[1] + (".SH" if a.startswith("1") else ".SZ")
        return a, code, a
    m = re.match(r"^(\d{6})\.(SH|SZ|BJ)$", a, re.IGNORECASE)   # 标准代码
    if m:
        prefix = "1" if m.group(2).upper() in ("SH", "BJ") else "0"
        secid = "%s.%s" % (prefix, m.group(1))
        return secid, a.upper(), a.upper()
    raise ValueError(
        "无法识别的指数：%r。可用预设：%s；或直接填代码，如 000001.SH / 399006.SZ / 1.000300"
        % (arg, "、".join(INDEX_PRESETS.keys()))
    )


def shift_years(d, n):
    """日期往前推 n 年（处理闰年 2 月 29 日）。"""
    y = d.year - int(n)
    try:
        return d.replace(year=y)
    except ValueError:
        return d.replace(year=y, day=28)


# ---------------------------------------------------------------------------
# HTTP：乐咕乐股（需要 cookie + CSRF + token 三重鉴权）
# ---------------------------------------------------------------------------

class LeguClient:
    """维护一个带 CookieJar 的会话，自动携带 _csrf 与 token 访问乐咕接口。"""

    def __init__(self, page_url=LEGU_PAGE_URL):
        self.page_url = page_url
        self.jar = CookieJar()
        self.opener = urlrequest.build_opener(
            urlrequest.HTTPCookieProcessor(self.jar)
        )
        self.opener.addheaders = [("User-Agent", USER_AGENT)]
        self.csrf = None
        self._init_session()

    def _init_session(self):
        log.info("打开页面建立会话：%s", self.page_url)
        try:
            resp = self.opener.open(self.page_url, timeout=30)
            html = resp.read().decode("utf-8", "ignore")
        except Exception as e:
            raise RuntimeError("获取乐咕页面失败（请检查网络/代理）：%s" % e) from e
        self.page_html = html
        self.csrf = self._extract_csrf(html)
        if not self.csrf:
            log.warning("页面中未找到 _csrf 标签，接口可能被拒绝，继续尝试……")
        else:
            log.info("已取得 _csrf（前 8 位 %s…）", self.csrf[:8])

    @staticmethod
    def _extract_csrf(html):
        for tag in re.findall(r"<meta\b[^>]*>", html):
            if "_csrf" in tag:
                m = re.search(r"content\s*=\s*['\"]([^'\"]+)['\"]", tag)
                if m:
                    return m.group(1)
        return None

    def get_json(self, api_url, token):
        headers = {
            "User-Agent": USER_AGENT,
            "Referer": self.page_url,
            "Accept": "application/json, text/plain, */*",
        }
        if self.csrf:
            headers["X-CSRF-Token"] = self.csrf
        url = api_url + "?" + urlparse.urlencode({"token": token})
        log.info("GET %s", url)
        req = urlrequest.Request(url, headers=headers)
        try:
            resp = self.opener.open(req, timeout=30)
            body = resp.read().decode("utf-8", "ignore")
        except urlerror.HTTPError as e:
            body = e.read().decode("utf-8", "ignore")
            log.error("HTTP %s：%s", e.code, body[:300])
            raise
        try:
            return json.loads(body)
        except json.JSONDecodeError as e:
            raise RuntimeError("接口返回非 JSON：%s ..." % body[:200]) from e


def get_token_lg(d):
    """乐咕 token = MD5( 日期.isoformat() )。"""
    return hashlib.md5(d.isoformat().encode("utf-8")).hexdigest()


def fetch_congestion(client):
    """
    获取大盘拥挤度历史数据。
    服务器按“当天日期”校验 token，为兼容客户端与服务器时区差，
    依次尝试 今天/昨天/明天/前天/后天。
    返回按日期升序的 [(date_str, close, congestion_percent)]。
    """
    offsets = (0, -1, 1, -2, 2)
    last_err = None
    for off in offsets:
        d = date.today() + timedelta(days=off)
        token = get_token_lg(d)
        try:
            data = client.get_json(LEGU_API_URL, token)
        except Exception as e:
            last_err = e
            log.warning("token 日期 %s 请求异常：%s", d.isoformat(), e)
            continue
        items = data.get("items") if isinstance(data, dict) else None
        if items:
            log.info("token 有效（服务器认可日期 %s），共 %d 条记录", d.isoformat(), len(items))
            rows = []
            dropped = 0
            dropped_sample = []
            for it in items:
                ds = parse_date_str(it.get("date"))
                close = _to_float(it.get("close"))
                con = _to_float(it.get("congestion"))
                if ds is None or close is None or con is None:
                    dropped += 1
                    if len(dropped_sample) < 3:
                        dropped_sample.append(it)
                    continue
                rows.append((ds, close, con))
            if dropped:
                log.warning("丢弃 %d 条无法解析的记录，样例：%s", dropped,
                            json.dumps(dropped_sample, ensure_ascii=False)[:400])
            rows.sort(key=lambda x: x[0])
            return rows
        log.warning("token 日期 %s 被拒绝：%s", d.isoformat(),
                    data.get("message") if isinstance(data, dict) else data)
    raise RuntimeError("无法获取拥挤度数据（token 均被拒绝）：%s" % last_err)


def scrape_recent_from_page(client):
    """
    乐咕 JSON 接口近期数据滞后（只到约两个月前），但网页「下载数据」表格有最近约 30 条。
    从会话已取得的页面 HTML 中解析该表格，返回按日期升序的 [(date_str, close, congestion%)]。
    """
    html = getattr(client, "page_html", None)
    if not html:
        log.warning("未取得网页 HTML，无法补充近期数据")
        return []
    out = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S | re.I):
        cells = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, re.S | re.I)
        cells = [re.sub(r"<[^>]+>", "", c).strip() for c in cells]
        if len(cells) >= 5 and re.match(r"^\d{4}-\d{2}-\d{2}$", cells[0]):
            d = cells[0]
            close = _to_float(cells[1])
            con = _to_float(cells[4])
            if close is not None and con is not None:
                out.append((d, close, con))
    out.sort(key=lambda x: x[0])
    if not out:
        log.warning("网页表格未解析到近期数据（网页结构可能变化）")
    return out


# ---------------------------------------------------------------------------
# HTTP：东方财富（指数日 K）
# ---------------------------------------------------------------------------

def _read_url(url, headers, timeout=20):
    """简单 GET 并返回 UTF-8 文本。"""
    req = urlrequest.Request(url, headers=headers)
    resp = urlrequest.urlopen(req, timeout=timeout)
    return resp.read().decode("utf-8", "ignore")


TENCENT_CHUNK = 800        # 腾讯单次最多拉取的日 K 根数（2000 内安全）


def fetch_index(secid, code, start, end):
    """
    获取指数日 K 收盘价（腾讯为主、分页拉全量；失败回退东方财富）。
    start/end 为 date 对象；返回按日期升序的 [(date_str, close)]。
    """
    try:
        rows = fetch_index_tencent(code, start, end)
        if rows:
            log.info("腾讯指数行情获取成功，共 %d 条", len(rows))
            return rows
        raise RuntimeError("腾讯返回空数据")
    except Exception as e:
        log.warning("腾讯指数行情失败（%s），回退到东方财富", e)
    return fetch_index_eastmoney(secid, start, end)


def fetch_index_tencent(code, start, end):
    """
    腾讯行情。code 形如 000001.SH / 399006.SZ。
    单次最多取 TENCENT_CHUNK 根，按需向前分页；返回按日期升序的 [(date_str, close)]。
    """
    num, mkt = code.split(".")
    tcode = mkt.lower() + num          # sh000001 / sz399006
    start_s = start.strftime("%Y-%m-%d") if start else "1990-01-01"
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://gu.qq.com/",
    }
    all_rows = {}
    cur_end = end                      # date 或 None
    for _ in range(40):                # 最多 40 页，防死循环
        end_s = cur_end.strftime("%Y-%m-%d") if cur_end else "2099-12-31"
        url = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?" + urlparse.urlencode({
            "param": "%s,day,%s,%s,%d," % (tcode, start_s, end_s, TENCENT_CHUNK),
        })
        log.info("GET %s", url)
        data = json.loads(_read_url(url, headers))
        node = (data.get("data") or {}).get(tcode) or {}
        klines = node.get("day") or node.get("qfqday") or []
        if not klines:
            break
        page = []
        for k in klines:
            try:
                page.append((k[0], float(k[2])))
            except (IndexError, ValueError, TypeError):
                continue
        if not page:
            break
        for d, c in page:
            all_rows[d] = c
        earliest = min(d for d, _ in page)
        if len(page) < TENCENT_CHUNK:      # 已到历史起点
            break
        if start and earliest <= start_s:
            break
        cur_end = datetime.strptime(earliest, "%Y-%m-%d").date() - timedelta(days=1)
        if start and cur_end < start:
            break
    return sorted(all_rows.items())


def fetch_index_eastmoney(secid, start, end):
    """
    东方财富指数行情（完整浏览器头 + 多主机 + 重试）。
    返回按日期升序的 [(date_str, close)]。
    """
    beg = start.strftime("%Y%m%d") if start else "19900101"
    end_s = end.strftime("%Y%m%d") if end else "20991231"
    params = {
        "secid": secid,
        "fields1": "f1,f2,f3,f4,f5,f6",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
        "klt": "101",
        "fqt": "1",
        "beg": beg,
        "end": end_s,
        "lmt": "5000",
    }
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": "http://quote.eastmoney.com/",
        "Connection": "keep-alive",
    }
    hosts = [
        "https://push2his.eastmoney.com",
        "https://48.push2his.eastmoney.com",
        "http://push2his.eastmoney.com",
    ]
    last_err = None
    for host in hosts:
        url = host + "/api/qt/stock/kline/get?" + urlparse.urlencode(params)
        for attempt in range(1, 4):
            try:
                log.info("GET %s", url)
                data = json.loads(_read_url(url, headers))
                klines = (data.get("data") or {}).get("klines") or []
                if klines:
                    rows = []
                    for k in klines:
                        parts = k.split(",")
                        if len(parts) >= 3:
                            try:
                                rows.append((parts[0], float(parts[2])))
                            except ValueError:
                                continue
                    rows.sort(key=lambda x: x[0])
                    log.info("东方财富指数行情获取成功，共 %d 条", len(rows))
                    return rows
                log.warning("东方财富返回空数据（host=%s 第 %d 次）", host, attempt)
            except Exception as e:
                last_err = e
                log.warning("东方财富请求失败（host=%s 第 %d 次）：%s", host, attempt, e)
            time.sleep(0.8 * attempt)
    raise RuntimeError("东方财富指数行情获取失败：%s" % last_err)


# ---------------------------------------------------------------------------
# 合并与绘图
# ---------------------------------------------------------------------------

def merge_on_date(cong_rows, idx_rows):
    """
    cong_rows: [(date, close, congestion)]
    idx_rows:  [(date, index_close)]
    返回按日期升序的 dict 列表：date / congestion / close(乐咕) / index_close。
    """
    idx_map = {d: c for d, c in idx_rows}
    out = []
    for d, c, con in cong_rows:
        if d in idx_map:
            out.append({
                "date": d,
                "congestion": con,
                "legu_close": c,
                "index_close": idx_map[d],
            })
    return out


def _matplotlib():
    import matplotlib
    import matplotlib.pyplot as plt
    import matplotlib.dates as mdates
    plt.rcParams["font.sans-serif"] = [
        "Microsoft YaHei", "SimHei", "PingFang SC",
        "Arial Unicode MS", "DejaVu Sans",
    ]
    plt.rcParams["axes.unicode_minus"] = False
    return plt, mdates


def plot_chart(merged, window, warn_level, index_name, out_png, show, ma_values):
    plt, mdates = _matplotlib()

    dates = [datetime.strptime(r["date"], "%Y-%m-%d") for r in merged]
    congestion_raw = [r["congestion"] for r in merged]
    congestion_ma = list(ma_values)     # 已由调用方按 merged 对齐（前 window-1 位可能为 None）
    index_close = [r["index_close"] for r in merged]

    fig, ax1 = plt.subplots(figsize=(16, 7.5), dpi=110)

    # 左轴：拥挤度
    ax1.plot(dates, congestion_raw, color="#d9d9d9", linewidth=1.0,
             label="拥挤度(原始)")
    ax1.plot(dates, congestion_ma, color="#d62728", linewidth=1.8,
             label="拥挤度 %d 日均线" % window)
    ax1.axhline(warn_level, color="#ff7f0e", linestyle="--", linewidth=1.4,
                label="警戒线 %.0f%%" % warn_level)
    ax1.set_ylabel("拥挤度 (%)")
    _peak = max(congestion_raw)
    _ma_valid = [v for v in congestion_ma if v is not None]
    if _ma_valid:
        _peak = max(_peak, max(_ma_valid))
    ax1.set_ylim(0, max(100, _peak * 1.15))
    ax1.grid(True, alpha=0.25)
    ax1.tick_params(axis="y", colors="#d62728")

    # 右轴：指数
    ax2 = ax1.twinx()
    ax2.plot(dates, index_close, color="#1f77b4", linewidth=1.2,
             label=index_name)
    ax2.set_ylabel(index_name)
    ax2.tick_params(axis="y", colors="#1f77b4")

    # x 轴日期
    ax1.xaxis.set_major_locator(mdates.AutoDateLocator(minticks=5, maxticks=12))
    ax1.xaxis.set_major_formatter(mdates.ConciseDateFormatter(
        ax1.xaxis.get_major_locator()))

    # 图例合并左右轴
    lines1, labels1 = ax1.get_legend_handles_labels()
    lines2, labels2 = ax2.get_legend_handles_labels()
    ax1.legend(lines1 + lines2, labels1 + labels2, loc="upper left",
               fontsize=9, ncol=1, framealpha=0.9)

    ax1.set_title(
        "大盘拥挤度（%d 日均线） × %s    %s ~ %s"
        % (window, index_name, merged[0]["date"], merged[-1]["date"]),
        fontsize=13,
    )
    fig.autofmt_xdate()

    fig.tight_layout()
    fig.savefig(out_png, bbox_inches="tight")
    log.info("图表已保存：%s", out_png)
    print("[图表] 已保存：%s" % out_png)
    if show:
        plt.show()
    plt.close(fig)


# ---------------------------------------------------------------------------
# CSV
# ---------------------------------------------------------------------------

def save_csv(merged, path):
    header = ["date", "congestion", "legu_close(上证指数)", "index_close"]
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        f.write(",".join(header) + "\n")
        for r in merged:
            f.write("%s,%.4f,%.4f,%.4f\n" % (
                r["date"], r["congestion"], r["legu_close"], r["index_close"]))
    log.info("数据已保存：%s", path)
    print("[数据] 已保存：%s" % path)


def load_cache(path):
    """读取本地缓存 CSV（date,close,congestion_pct）→ {date: (close, congestion_pct)}。"""
    cache = {}
    if not os.path.exists(path):
        log.info("本地缓存不存在，首次运行将新建：%s", path)
        return cache
    try:
        with open(path, "r", encoding="utf-8-sig", newline="") as f:
            for row in csv.reader(f):
                if len(row) < 3:
                    continue
                d = row[0].strip()
                if not re.match(r"^\d{4}-\d{2}-\d{2}$", d):
                    continue
                c = _to_float(row[1])
                v = _to_float(row[2])
                if c is not None and v is not None:
                    cache[d] = (c, v)
        log.info("已读取本地缓存 %s：%d 条", path, len(cache))
    except Exception as e:
        log.warning("读取本地缓存失败（%s），本次忽略：%s", path, e)
    return cache


def save_cache(path, cache):
    """把缓存写回 CSV（按日期升序）。"""
    try:
        with open(path, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["date", "close", "congestion"])
            for d in sorted(cache):
                c, v = cache[d]
                writer.writerow([d, "%.4f" % c, "%.4f" % v])
        log.info("已保存本地缓存 %s：%d 条", path, len(cache))
    except Exception as e:
        log.warning("保存本地缓存失败（%s）：%s", path, e)


def load_index_cache(path):
    """读取多指数缓存 CSV（date,code,close）→ {code: {date: close}}。"""
    data = {}
    if not os.path.exists(path):
        log.info("多指数缓存不存在，首次使用某指数时新建：%s", path)
        return data
    try:
        with open(path, "r", encoding="utf-8-sig", newline="") as f:
            for row in csv.reader(f):
                if len(row) < 3:
                    continue
                d = row[0].strip()
                cd = row[1].strip().upper()
                if not re.match(r"^\d{4}-\d{2}-\d{2}$", d) or not cd:
                    continue
                c = _to_float(row[2])
                if c is not None:
                    data.setdefault(cd, {})[d] = c
        log.info("已读取多指数缓存 %s：%d 个指数", path, len(data))
    except Exception as e:
        log.warning("读取多指数缓存失败（%s），本次忽略：%s", path, e)
    return data


def save_index_cache(path, data):
    """把多指数缓存写回 CSV（date,code,close）。"""
    try:
        with open(path, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["date", "code", "close"])
            for cd in sorted(data):
                for d in sorted(data[cd]):
                    writer.writerow([d, cd, "%.4f" % data[cd][d]])
        log.info("已保存多指数缓存 %s：%d 个指数", path, len(data))
    except Exception as e:
        log.warning("保存多指数缓存失败（%s）：%s", path, e)


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def harden_console():
    """让控制台输出在遇到无法编码的字符时用 '?' 替换而不是抛异常。"""
    for stream in (sys.stdout, sys.stderr):
        enc = getattr(stream, "encoding", None) or "utf-8"
        try:
            stream.reconfigure(encoding=enc, errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def setup_logging(log_path):
    handlers = [
        logging.FileHandler(log_path, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ]
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=handlers,
    )


def resolve_period(args, cong_rows):
    today = date.today()
    if args.years is not None:
        if args.start or args.end:
            raise SystemExit("--years 与 --start/--end 不能同时使用")
        start = shift_years(today, args.years)
        end = today
    else:
        start = parse_date_str(args.start) if args.start else None
        end = parse_date_str(args.end) if args.end else today
        if start is None and cong_rows:
            start = cong_rows[0][0]      # 默认取拥挤度数据起点
        if start is None:
            start = shift_years(today, 5)
    start_d = datetime.strptime(str(start), "%Y-%m-%d").date()
    end_d = datetime.strptime(str(end), "%Y-%m-%d").date()
    if start_d > end_d:
        raise SystemExit("起始日期晚于结束日期：%s > %s" % (start, end))
    return start_d, end_d


def parse_args(argv=None):
    p = argparse.ArgumentParser(
        description="大盘拥挤度 × 指数 双轴曲线（乐咕乐股拥挤度 + 东方财富指数）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("-i", "--index", default="上证指数",
                   help="右轴指数：上证指数/深证成指/创业板指/沪深300/中证500/中证1000/上证50/科创50，"
                        "或直接填代码如 399006.SZ / 000300.SH / 1.000300（默认：上证指数）")
    g = p.add_argument_group("时间段（三选一，默认取全部历史）")
    g.add_argument("--years", type=float,
                   help="近 N 年（如 3、5、2.5）")
    g.add_argument("--start", help="起始日期 YYYY-MM-DD")
    g.add_argument("--end", help="结束日期 YYYY-MM-DD（默认今天）")
    p.add_argument("--ma", type=int, default=5, help="拥挤度均线窗口（默认 5）")
    p.add_argument("--warn", type=float, default=50.0, help="警戒线百分比（默认 50）")
    p.add_argument("-o", "--output", help="输出 PNG 路径（默认自动命名）")
    p.add_argument("--no-csv", action="store_true", help="不导出 CSV")
    p.add_argument("--show", action="store_true", help="生成后弹出交互窗口")
    p.add_argument("--log", help="日志文件路径（默认自动命名）")
    p.add_argument("--cache", default="congestion_cache.csv",
                   help="拥挤度缓存文件（默认 congestion_cache.csv，数据只进不出）")
    p.add_argument("--index-cache", default="index_cache.csv",
                   help="多指数缓存文件（默认 index_cache.csv，存各指数收盘价）")
    return p.parse_args(argv)


def main(argv=None):
    t0 = time.time()
    harden_console()
    args = parse_args(argv)

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = args.log or ("congestion_log_%s.log" % stamp)
    setup_logging(log_path)

    log.info("=" * 60)
    log.info("启动：大盘拥挤度 × 指数 双轴曲线生成器")
    log.info("参数：%s", vars(args))
    log.info("日志文件：%s", log_path)

    try:
        # 1. 解析指数
        secid, code, index_name = resolve_secid(args.index)
        log.info("右轴指数：%s（secid=%s，代码=%s）", index_name, secid, code)

        # 2. 获取拥挤度
        client = LeguClient()
        cong_rows = fetch_congestion(client)
        if len(cong_rows) < 5:
            raise RuntimeError("拥挤度数据过少（%d 条），无法计算均线" % len(cong_rows))
        log.info("拥挤度数据范围：%s ~ %s，共 %d 条",
                 cong_rows[0][0], cong_rows[-1][0], len(cong_rows))

        # 2.5 乐咕 JSON 接口近期数据滞后，从网页「下载数据」表格补充最近数据
        recent_rows = scrape_recent_from_page(client)
        if recent_rows:
            existing = {r[0] for r in cong_rows}
            added = 0
            for d, c, con in recent_rows:
                if d not in existing:
                    cong_rows.append((d, c, con))
                    added += 1
            cong_rows.sort(key=lambda x: x[0])
            log.info("已从网页表格补充近期数据 %d 条（%s ~ %s）",
                     added, recent_rows[0][0], recent_rows[-1][0])

        # 3. 归一化拥挤度（小数 -> 百分比）
        con_vals = [r[2] for r in cong_rows]
        con_vals_norm, scaled = normalize_congestion(con_vals)
        cong_rows = [(d, c, v) for (d, c, _), v in zip(cong_rows, con_vals_norm)]

        # 3.5 合并本地缓存（数据只进不出：历史抓到的永久保留，此后不会丢失）
        cache = load_cache(args.cache)
        before_n = len(cache)
        for d, c, v in cong_rows:
            cache[d] = (c, v)
        save_cache(args.cache, cache)
        cong_rows = [(d, c, v) for d, (c, v) in sorted(cache.items())]
        log.info("缓存合并后数据：%s ~ %s，共 %d 条（本次新增 %d 条）",
                 cong_rows[0][0], cong_rows[-1][0], len(cong_rows),
                 len(cong_rows) - before_n)

        # 4. 计算均线（基于缓存合并后的完整序列，保证与绘图日期对齐）
        con_vals_final = [r[2] for r in cong_rows]
        ma_vals = moving_average(con_vals_final, args.ma)

        # 5. 时间段
        start_d, end_d = resolve_period(args, cong_rows)
        log.info("目标时间段：%s ~ %s", start_d, end_d)

        # 6. 获取指数行情（覆盖目标时间段），并写入多指数缓存
        if code == "000001.SH":
            # 上证指数直接复用乐咕数据自带的收盘价，避免依赖第三方行情接口
            idx_rows = [(d, c) for (d, c, _) in cong_rows]
            log.info("右轴为上证指数，直接使用乐咕数据自带收盘价，共 %d 条", len(idx_rows))
        else:
            idx_all = load_index_cache(args.index_cache)
            try:
                fresh = fetch_index(secid, code, start_d, end_d)
            except Exception as e:
                log.warning("指数行情获取失败（%s），尝试使用本地多指数缓存", e)
                fresh = []
            if fresh:
                idx_all.setdefault(code, {}).update(dict(fresh))
                save_index_cache(args.index_cache, idx_all)
                idx_rows = sorted(idx_all[code].items())
                log.info("指数行情已更新缓存 %s：%s 共 %d 条",
                         args.index_cache, code, len(idx_rows))
            elif idx_all.get(code):
                idx_rows = sorted(idx_all[code].items())
                log.warning("使用本地多指数缓存：%s 共 %d 条（可能不含最新交易日）",
                            code, len(idx_rows))
            else:
                raise RuntimeError("指数行情获取失败，且本地无该指数缓存：%s" % code)

        # 7. 按日期合并
        merged = merge_on_date(cong_rows, idx_rows)
        if not merged:
            raise RuntimeError("拥挤度与指数没有重合的交易日，无法绘图")
        # 过滤到目标时间段
        s, e = start_d.strftime("%Y-%m-%d"), end_d.strftime("%Y-%m-%d")
        merged = [r for r in merged if s <= r["date"] <= e]
        if len(merged) < 2:
            raise RuntimeError("目标时间段内数据点不足（%d 条）" % len(merged))
        log.info("合并后数据：%s ~ %s，共 %d 个交易日",
                 merged[0]["date"], merged[-1]["date"], len(merged))

        # 8. 输出
        out_png = args.output or ("congestion_%s_%s_%s.png"
                                  % (code, merged[0]["date"], merged[-1]["date"]))
        if not args.no_csv:
            csv_path = out_png.rsplit(".", 1)[0] + ".csv"
            save_csv(merged, csv_path)

        # 按日期把拥挤度均线对齐到 merged 各行（merged 可能是全量的时间段子集）
        ma_by_date = dict(zip([r[0] for r in cong_rows], ma_vals))
        merged_ma = [ma_by_date[r["date"]] for r in merged]
        plot_chart(merged, args.ma, args.warn, index_name, out_png,
                   args.show, merged_ma)

        # 9. 摘要
        last = merged[-1]
        latest_ma = ma_vals[[r[0] for r in cong_rows].index(last["date"])]
        print("\n===== 摘要 =====")
        print("指数：%s（%s）" % (index_name, code))
        print("时间段：%s ~ %s（%d 个交易日）" % (merged[0]["date"], last["date"], len(merged)))
        print("最新交易日：%s" % last["date"])
        print("拥挤度(原始)：%.2f%%" % last["congestion"])
        print("拥挤度(%d日均线)：%.2f%%" % (args.ma, latest_ma))
        print("警戒线：%.0f%%" % args.warn)
        print("%s 收盘：%.2f" % (index_name, last["index_close"]))
        if latest_ma is not None and latest_ma >= args.warn:
            print("提示：拥挤度 %d 日均线已触及/超过警戒线 %.0f%%，存在结构拥挤风险。"
                  % (args.ma, args.warn))
        print("日志：%s" % log_path)

    except SystemExit:
        raise
    except Exception as e:
        log.exception("运行失败：%s", e)
        print("\n[错误] %s\n（详见日志：%s）" % (e, log_path), file=sys.stderr)
        sys.exit(1)
    finally:
        log.info("总耗时：%.2f 秒", time.time() - t0)


if __name__ == "__main__":
    main()
