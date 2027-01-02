#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""低频多源抓取指数 5 年市盈率历史序列，计算分位并筛选低于阈值（默认 20%）的指数。

数据源优先级与熔断策略：
1. 韭圈儿（pre.jiucaishuo.com/v4/open-ai/index-data）：主源，日频 5 年 PE(TTM)，覆盖中证/深证/国证主流指数；
2. 蛋卷基金（danjuanfunds.com/djapi/index_eva/pe_history）：备选，周频 5 年 PE，补齐部分国证/深证指数；
3. 中证官网（csindex.com.cn/csindex-home/perf/index-perf）：官方日频滚动市盈率，低频节流，遇 WAF 403/429 立即熔断；
4. 乐咕乐股（legulegu.com/api/stockdata/index-basic-pe）：周频滚动市盈率兜底。

所有通道遇到 HTTP 401/403/429/501 或非 JSON 拦截页时立即熔断该通道，不通过换 UA/代理/高频重试绕过限制。
支持按指数粒度的本地断点缓存（data/pe_screener_cache/），适合全量官方目录扫描断点续跑。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import random
import re
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any

import requests

try:
    from .catalog import (
        DEFAULT_UNIVERSE_PATH,
        USER_AGENT,
        build_universe,
        filter_universe,
    )
    from .core import (
        BJ_TZ,
        DEFAULT_THRESHOLD,
        DEFAULT_YEARS,
        GROUPS,
        MAX_STALE_DAYS,
        atomic_write_json,
        atomic_write_text,
        bj_today,
        build_snapshot_payload,
        check_snapshot,
        compute_pe_stats,
        downsample_series,
        export_csv,
        export_excel,
        normalize_pe_series,
        render_markdown_report,
        window_bounds,
    )
except ImportError:
    from catalog import (
        DEFAULT_UNIVERSE_PATH,
        USER_AGENT,
        build_universe,
        filter_universe,
    )
    from core import (
        BJ_TZ,
        DEFAULT_THRESHOLD,
        DEFAULT_YEARS,
        GROUPS,
        MAX_STALE_DAYS,
        atomic_write_json,
        atomic_write_text,
        bj_today,
        build_snapshot_payload,
        check_snapshot,
        compute_pe_stats,
        downsample_series,
        export_csv,
        export_excel,
        normalize_pe_series,
        render_markdown_report,
        window_bounds,
    )

LOG = logging.getLogger("pe-screener-fetch")
ROOT = Path(__file__).resolve().parent

JCS_URL = "https://pre.jiucaishuo.com/v4/open-ai/index-data"
JCS_HEADER = ["日期", "收盘价", "pe", "pb", "roe"]
DJ_URL_TMPL = "https://danjuanfunds.com/djapi/index_eva/pe_history/{code}"
CSI_PERF_URL = "https://www.csindex.com.cn/csindex-home/perf/index-perf"
LEGU_PAGE_URL = "https://legulegu.com/stockdata/sz50-ttm-lyr"
LEGU_API_URL = "https://legulegu.com/api/stockdata/index-basic-pe"

LEGU_SUPPORTED: dict[str, str] = {
    "000016": "000016.SH",
    "000300": "000300.SH",
    "000009": "000009.SH",
    "000010": "000010.SH",
    "000015": "000015.SH",
    "000903": "000903.SH",
    "000905": "000905.SH",
    "000906": "000906.SH",
    "000852": "000852.SH",
    "399006": "399006.SZ",
    "399303": "399303.SZ",
    "399324": "399324.SZ",
    "399330": "399330.SZ",
    "399673": "399673.SZ",
}

RATE_LIMIT_STATUSES = (401, 403, 429, 501)


class ChannelLimitedError(RuntimeError):
    """上游通道限流或拒绝访问；立即熔断该通道。"""


class Pacer:
    """低频请求节流器。"""

    def __init__(
        self,
        min_interval: float = 0.8,
        *,
        jitter: float = 0.3,
        clock=time.monotonic,
        sleep=time.sleep,
        rng=random.uniform,
    ) -> None:
        self.min_interval = max(0.0, float(min_interval))
        self.jitter = max(0.0, float(jitter))
        self.clock = clock
        self.sleep = sleep
        self.rng = rng
        self._last: float | None = None

    def wait(self) -> None:
        now = self.clock()
        if self._last is not None and self.min_interval > 0:
            elapsed = now - self._last
            gap = max(0.0, self.min_interval - elapsed) + (self.rng(0.0, self.jitter) if self.jitter > 0 else 0.0)
            if gap > 0:
                self.sleep(gap)
        self._last = self.clock()


def _bj_now() -> datetime:
    return datetime.now(BJ_TZ)


def _parse_optional_pe(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if val == val and abs(val) != float("inf") else None
    text = str(raw).strip()
    if not text or text.lower() in ("-", "--", "null", "none", "nan", "n/a"):
        return None
    try:
        val = float(text)
    except ValueError:
        return None
    return val if val == val and abs(val) != float("inf") else None


def fetch_jiucaishuo_pe(
    api_code: str,
    start: date,
    end: date,
    session: requests.Session,
    pacer: Pacer,
    *,
    timeout: int = 20,
    retries: int = 2,
) -> list[tuple[str, float | None]]:
    """从韭圈儿公开接口获取指数日频 PE(TTM) 序列。"""
    payload = {"code": api_code, "start_time": start.isoformat(), "end_time": end.isoformat()}
    headers = {
        "User-Agent": USER_AGENT,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        pacer.wait()
        try:
            resp = session.post(JCS_URL, json=payload, headers=headers, timeout=timeout)
            if resp.status_code in RATE_LIMIT_STATUSES:
                raise ChannelLimitedError(f"韭圈儿 HTTP {resp.status_code}，熔断该通道")
            resp.raise_for_status()
            ctype = resp.headers.get("Content-Type", "").lower()
            if "json" not in ctype:
                raise ChannelLimitedError(f"韭圈儿返回非 JSON（{ctype}），熔断该通道")
            body = resp.json()
            if not isinstance(body, dict):
                raise ValueError(f"{api_code} 韭圈儿返回结构异常")
            if body.get("code") != 0:
                msg = str(body.get("msg", ""))[:80]
                if "频繁" in msg or "限流" in msg or "limit" in msg.lower():
                    raise ChannelLimitedError(f"韭圈儿接口限流：{msg}")
                return []
            table = body.get("data")
            if not isinstance(table, list) or len(table) < 2:
                return []
            if table[0] != JCS_HEADER:
                raise ValueError(f"{api_code} 韭圈儿表头变更：{table[0]!r}")
            rows: list[tuple[str, float | None]] = []
            for row in table[1:]:
                if not isinstance(row, list) or len(row) != len(JCS_HEADER):
                    continue
                d_str = str(row[0]).strip()
                pe_val = _parse_optional_pe(row[2])
                rows.append((d_str, pe_val))
            return rows
        except ChannelLimitedError:
            raise
        except (requests.RequestException, TimeoutError, OSError) as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(2.5 * attempt)
    raise RuntimeError(f"韭圈儿请求 {api_code} 网络失败：{last_err}") from last_err


def fetch_danjuan_pe(
    dj_code: str,
    start: date,
    end: date,
    session: requests.Session,
    pacer: Pacer,
    *,
    timeout: int = 20,
    retries: int = 2,
) -> list[tuple[str, float | None]]:
    """从蛋卷基金获取周频 PE 历史序列（按区间长度自适应 5y / 10y / all）。"""
    url = DJ_URL_TMPL.format(code=dj_code)
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    span_from_today = (max(end, bj_today()) - start).days
    if span_from_today <= 5 * 366:
        day_param = "5y"
    elif span_from_today <= 10 * 366:
        day_param = "10y"
    else:
        day_param = "all"
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        pacer.wait()
        try:
            resp = session.get(url, params={"day": day_param}, headers=headers, timeout=timeout)
            if resp.status_code in RATE_LIMIT_STATUSES:
                raise ChannelLimitedError(f"蛋卷基金 HTTP {resp.status_code}，熔断该通道")
            if resp.status_code == 404:
                return []
            resp.raise_for_status()
            ctype = resp.headers.get("Content-Type", "").lower()
            if "json" not in ctype:
                raise ChannelLimitedError(f"蛋卷基金返回非 JSON（{ctype}），熔断该通道")
            body = resp.json()
            pts = (body.get("data") or {}).get("index_eva_pe_growths") or []
            rows: list[tuple[str, float | None]] = []
            for pt in pts:
                ts_ms = pt.get("ts")
                if ts_ms is None:
                    continue
                d_str = datetime.fromtimestamp(float(ts_ms) / 1000.0, tz=BJ_TZ).date().isoformat()
                pe_val = _parse_optional_pe(pt.get("pe"))
                rows.append((d_str, pe_val))
            return rows
        except ChannelLimitedError:
            raise
        except (requests.RequestException, TimeoutError, OSError) as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(2.5 * attempt)
    raise RuntimeError(f"蛋卷基金请求 {dj_code} 网络失败：{last_err}") from last_err


def fetch_csindex_pe(
    code: str,
    start: date,
    end: date,
    session: requests.Session,
    pacer: Pacer,
    *,
    timeout: int = 20,
) -> list[tuple[str, float | None]]:
    """从中证指数官网获取日频滚动市盈率（peg）；遇 403/429 或 WAF 页立即熔断。"""
    pacer.wait()
    resp = session.get(
        CSI_PERF_URL,
        params={
            "indexCode": code,
            "startDate": start.strftime("%Y%m%d"),
            "endDate": end.strftime("%Y%m%d"),
        },
        headers={
            "User-Agent": USER_AGENT,
            "Referer": "https://www.csindex.com.cn/",
            "Accept": "application/json",
        },
        timeout=timeout,
    )
    if resp.status_code in RATE_LIMIT_STATUSES:
        raise ChannelLimitedError(f"中证官网 HTTP {resp.status_code}，熔断该通道")
    resp.raise_for_status()
    text = resp.text.strip()
    if not text.startswith("{"):
        raise ChannelLimitedError("中证官网返回非 JSON（触发 WAF 频控），熔断该通道")
    body = resp.json()
    data = body.get("data") or []
    rows: list[tuple[str, float | None]] = []
    for item in data:
        td = str(item.get("tradeDate") or "").strip()
        if len(td) == 8 and td.isdigit():
            d_str = f"{td[:4]}-{td[4:6]}-{td[6:8]}"
        elif len(td) == 10:
            d_str = td
        else:
            continue
        pe_val = _parse_optional_pe(item.get("peg"))
        rows.append((d_str, pe_val))
    return rows


def _extract_csrf(html: str) -> tuple[str | None, str]:
    token_m = (
        re.search(r'<meta[^>]+name=["\']_csrf["\'][^>]+content=["\']([^"\']+)["\']', html)
        or re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+name=["\']_csrf["\']', html)
    )
    header_m = (
        re.search(r'<meta[^>]+name=["\']_csrf_header["\'][^>]+content=["\']([^"\']+)["\']', html)
        or re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+name=["\']_csrf_header["\']', html)
    )
    return (token_m.group(1) if token_m else None), (header_m.group(1) if header_m else "X-CSRF-TOKEN")


class LeguClient:
    """乐咕乐股延迟初始化客户端（仅在实际触发兜底时抓取一次 CSRF）。"""

    def __init__(self, session: requests.Session) -> None:
        self.session = session
        self._csrf: str | None = None
        self._csrf_header: str = "X-CSRF-TOKEN"
        self._ready = False

    def _ensure_ready(self) -> None:
        if self._ready:
            return
        resp = self.session.get(LEGU_PAGE_URL, headers={"User-Agent": USER_AGENT}, timeout=15)
        if resp.status_code in RATE_LIMIT_STATUSES:
            raise ChannelLimitedError(f"乐咕乐股 HTTP {resp.status_code}，熔断该通道")
        resp.raise_for_status()
        self._csrf, self._csrf_header = _extract_csrf(resp.text)
        self._ready = True

    def fetch_pe(self, legu_code: str, pacer: Pacer, *, today: date | None = None) -> list[tuple[str, float | None]]:
        self._ensure_ready()
        pacer.wait()
        ref = today or bj_today()
        tok = hashlib.md5(ref.isoformat().encode("utf-8")).hexdigest().lower()
        headers = {"User-Agent": USER_AGENT, "Referer": LEGU_PAGE_URL}
        if self._csrf:
            headers[self._csrf_header] = self._csrf
        resp = self.session.get(
            LEGU_API_URL,
            params={"token": tok, "indexCode": legu_code},
            headers=headers,
            timeout=20,
        )
        if resp.status_code in RATE_LIMIT_STATUSES:
            raise ChannelLimitedError(f"乐咕乐股 HTTP {resp.status_code}，熔断该通道")
        resp.raise_for_status()
        if "json" not in resp.headers.get("Content-Type", "").lower():
            raise ChannelLimitedError("乐咕乐股返回非 JSON，熔断该通道")
        items = (resp.json() or {}).get("data") or []
        rows: list[tuple[str, float | None]] = []
        for it in items:
            raw_d = it.get("date")
            if raw_d is None:
                continue
            if isinstance(raw_d, (int, float)):
                d_str = datetime.fromtimestamp(float(raw_d) / 1000.0, tz=BJ_TZ).date().isoformat()
            else:
                d_str = str(raw_d)[:10]
            pe_val = _parse_optional_pe(it.get("addTtmPe"))
            rows.append((d_str, pe_val))
        return rows


class MultiSourcePEFetcher:
    """多源 PE 抓取调度器：支持通道级熔断与本地断点缓存。"""

    def __init__(
        self,
        *,
        session: requests.Session | None = None,
        interval: float = 0.8,
        csi_interval: float = 6.5,
        enable_csindex: bool = False,
        cache_dir: Path | None = None,
        use_cache: bool = True,
        jcs_fn=fetch_jiucaishuo_pe,
        dj_fn=fetch_danjuan_pe,
        csi_fn=fetch_csindex_pe,
        legu_client: LeguClient | None = None,
    ) -> None:
        self.session = session or requests.Session()
        self.pacer = Pacer(min_interval=interval, jitter=min(0.4, interval * 0.35))
        self.csi_pacer = Pacer(min_interval=max(6.0, csi_interval), jitter=1.0)
        self.enable_csindex = enable_csindex
        self.cache_dir = cache_dir
        self.use_cache = use_cache
        self.jcs_fn = jcs_fn
        self.dj_fn = dj_fn
        self.csi_fn = csi_fn
        self.legu_client = legu_client or LeguClient(self.session)
        self.tripped: set[str] = set()

    def _cache_path(self, item: dict[str, Any], start: date, end: date) -> Path | None:
        if not self.cache_dir:
            return None
        safe_group = hashlib.md5(str(item.get("group", "")).encode("utf-8")).hexdigest()[:8]
        safe_code = re.sub(r"[^0-9A-Za-z_-]", "_", item["code"])
        return self.cache_dir / f"{safe_group}_{safe_code}_{start.isoformat()}_{end.isoformat()}.json"

    def _read_cache(self, path: Path | None) -> dict[str, Any] | None:
        if not self.use_cache or path is None or not path.is_file():
            return None
        try:
            cached = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(cached, dict) and isinstance(cached.get("rows"), list) and cached.get("source"):
                return cached
        except Exception as exc:
            LOG.warning("忽略损坏缓存 %s：%s", path, exc)
        return None

    def _write_cache(self, path: Path | None, data: dict[str, Any]) -> None:
        if not self.use_cache or path is None:
            return
        try:
            atomic_write_json(path, data)
        except Exception as exc:
            LOG.warning("写入缓存 %s 失败（不影响主流程）：%s", path, exc)

    def _evaluate_candidate(
        self,
        raw_rows: list[tuple[str, float | None]],
        *,
        code: str,
        start: date,
        end: date,
        today: date,
        freq: str,
        threshold: float,
        min_samples: int | None,
    ) -> tuple[list[tuple[str, float]], dict[str, Any]] | None:
        if not raw_rows:
            return None
        try:
            valid_rows, audit = normalize_pe_series(raw_rows, code, start, end, today=today)
            stats = compute_pe_stats(
                valid_rows,
                audit,
                end=end,
                freq=freq,
                threshold=threshold,
                min_samples=min_samples,
            )
            return valid_rows, stats
        except ValueError:
            return None

    def fetch_one(
        self,
        item: dict[str, Any],
        start: date,
        end: date,
        *,
        today: date,
        threshold: float = DEFAULT_THRESHOLD,
        min_samples: int | None = None,
    ) -> dict[str, Any] | None:
        """依次尝试多源抓取并返回标准化记录；优先新鲜有效数据。"""
        code = item["code"]
        now_bj = _bj_now()
        is_post_close_today = (
            end == today
            and now_bj.date() == today
            and (now_bj.hour, now_bj.minute) >= (15, 5)
        )
        cache_path = self._cache_path(item, start, end)
        cached = self._read_cache(cache_path)
        if cached is not None:
            raw_rows = [(str(r[0]), None if r[1] is None else float(r[1])) for r in cached["rows"]]
            eval_res = self._evaluate_candidate(
                raw_rows,
                code=code,
                start=start,
                end=end,
                today=today,
                freq=cached["freq"],
                threshold=threshold,
                min_samples=min_samples,
            )
            if eval_res is not None:
                valid_rows, stats = eval_res
                preclose_stale = (
                    is_post_close_today
                    and not cached.get("cached_after_close", False)
                    and stats["latest_date"] < end.isoformat()
                )
                if not stats["is_stale"] and not preclose_stale:
                    return self._build_item_record(
                        item,
                        valid_rows=valid_rows,
                        stats=stats,
                        source=cached["source"],
                        freq=cached["freq"],
                        api_code=cached["api_code"],
                    )

        best_stale: tuple[list[tuple[str, float]], dict[str, Any], str, str, str] | None = None

        def _cache_payload(source: str, freq: str, api_code: str, raw_rows_src: list[tuple[str, float | None]]) -> dict[str, Any]:
            return {
                "source": source,
                "freq": freq,
                "api_code": api_code,
                "cached_after_close": is_post_close_today,
                "rows": [[d, v] for d, v in raw_rows_src],
            }

        # 通道 1：韭圈儿（日频）
        if "jiucaishuo" not in self.tripped:
            for api_code in item.get("api_codes", []):
                try:
                    raw_rows = self.jcs_fn(api_code, start, end, self.session, self.pacer)
                except ChannelLimitedError as exc:
                    LOG.warning("通道 jiucaishuo 触发熔断：%s", exc)
                    self.tripped.add("jiucaishuo")
                    break
                except Exception as exc:
                    LOG.debug("%s 韭圈儿(%s) 失败：%s", code, api_code, exc)
                    continue
                eval_res = self._evaluate_candidate(
                    raw_rows,
                    code=code,
                    start=start,
                    end=end,
                    today=today,
                    freq="daily",
                    threshold=threshold,
                    min_samples=min_samples,
                )
                if eval_res is None:
                    continue
                valid_rows, stats = eval_res
                if not stats["is_stale"]:
                    self._write_cache(cache_path, _cache_payload("韭圈儿", "daily", api_code, raw_rows))
                    return self._build_item_record(
                        item, valid_rows=valid_rows, stats=stats,
                        source="韭圈儿", freq="daily", api_code=api_code,
                    )
                if best_stale is None or stats["latest_date"] > best_stale[1]["latest_date"]:
                    best_stale = (valid_rows, stats, "韭圈儿", "daily", api_code)

        # 通道 2：蛋卷基金（周频，补齐部分国证/深证指数）
        dj_code = item.get("danjuan_code")
        if dj_code and "danjuan" not in self.tripped:
            try:
                raw_rows = self.dj_fn(dj_code, start, end, self.session, self.pacer)
                eval_res = self._evaluate_candidate(
                    raw_rows,
                    code=code,
                    start=start,
                    end=end,
                    today=today,
                    freq="weekly",
                    threshold=threshold,
                    min_samples=min_samples,
                )
                if eval_res is not None:
                    valid_rows, stats = eval_res
                    if not stats["is_stale"]:
                        self._write_cache(cache_path, _cache_payload("蛋卷基金", "weekly", dj_code, raw_rows))
                        return self._build_item_record(
                            item, valid_rows=valid_rows, stats=stats,
                            source="蛋卷基金", freq="weekly", api_code=dj_code,
                        )
                    if best_stale is None or stats["latest_date"] > best_stale[1]["latest_date"]:
                        best_stale = (valid_rows, stats, "蛋卷基金", "weekly", dj_code)
            except ChannelLimitedError as exc:
                LOG.warning("通道 danjuan 触发熔断：%s", exc)
                self.tripped.add("danjuan")
            except Exception as exc:
                LOG.debug("%s 蛋卷(%s) 失败：%s", code, dj_code, exc)

        # 通道 3：中证官网（官方日频 peg，仅中证指数且启用时调用）
        if self.enable_csindex and item.get("csi_supported") and "csindex" not in self.tripped:
            try:
                raw_rows = self.csi_fn(code, start, end, self.session, self.csi_pacer)
                eval_res = self._evaluate_candidate(
                    raw_rows,
                    code=code,
                    start=start,
                    end=end,
                    today=today,
                    freq="daily",
                    threshold=threshold,
                    min_samples=min_samples,
                )
                if eval_res is not None:
                    valid_rows, stats = eval_res
                    if not stats["is_stale"]:
                        self._write_cache(cache_path, _cache_payload("中证指数官网", "daily", code, raw_rows))
                        return self._build_item_record(
                            item, valid_rows=valid_rows, stats=stats,
                            source="中证指数官网", freq="daily", api_code=code,
                        )
                    if best_stale is None or stats["latest_date"] > best_stale[1]["latest_date"]:
                        best_stale = (valid_rows, stats, "中证指数官网", "daily", code)
            except ChannelLimitedError as exc:
                LOG.warning("通道 csindex 触发熔断：%s", exc)
                self.tripped.add("csindex")
            except Exception as exc:
                LOG.debug("%s 中证官网失败：%s", code, exc)

        # 通道 4：乐咕乐股兜底
        legu_code = LEGU_SUPPORTED.get(code)
        if legu_code and "legulegu" not in self.tripped:
            try:
                raw_rows = self.legu_client.fetch_pe(legu_code, self.pacer, today=today)
                eval_res = self._evaluate_candidate(
                    raw_rows,
                    code=code,
                    start=start,
                    end=end,
                    today=today,
                    freq="weekly",
                    threshold=threshold,
                    min_samples=min_samples,
                )
                if eval_res is not None:
                    valid_rows, stats = eval_res
                    if not stats["is_stale"]:
                        self._write_cache(cache_path, _cache_payload("乐咕乐股", "weekly", legu_code, raw_rows))
                        return self._build_item_record(
                            item, valid_rows=valid_rows, stats=stats,
                            source="乐咕乐股", freq="weekly", api_code=legu_code,
                        )
                    if best_stale is None or stats["latest_date"] > best_stale[1]["latest_date"]:
                        best_stale = (valid_rows, stats, "乐咕乐股", "weekly", legu_code)
            except ChannelLimitedError as exc:
                LOG.warning("通道 legulegu 触发熔断：%s", exc)
                self.tripped.add("legulegu")
            except Exception as exc:
                LOG.debug("%s 乐咕乐股(%s) 失败：%s", code, legu_code, exc)

        if best_stale is not None:
            valid_rows, stats, source, freq, api_code = best_stale
            return self._build_item_record(
                item, valid_rows=valid_rows, stats=stats,
                source=source, freq=freq, api_code=api_code,
            )
        return None

    @staticmethod
    def _build_item_record(
        item: dict[str, Any],
        *,
        valid_rows: list[tuple[str, float]],
        stats: dict[str, Any],
        source: str,
        freq: str,
        api_code: str,
    ) -> dict[str, Any]:
        return {
            "code": item["code"],
            "name": item["name"],
            "group": item["group"],
            "category": item["category"],
            "official_label": item.get("official_label") or item["category"],
            "official_series": item.get("official_series") or item["group"],
            "tracked": bool(item.get("tracked", True)),
            "source": source,
            "freq": freq,
            "api_code": api_code,
            "stats": stats,
            "series": downsample_series(valid_rows),
        }


def run_screen(
    *,
    universe_mode: str = "curated",
    curated_path: Path = DEFAULT_UNIVERSE_PATH,
    groups: list[str] | None = None,
    categories: list[str] | None = None,
    codes: list[str] | None = None,
    years: int = DEFAULT_YEARS,
    threshold: float = DEFAULT_THRESHOLD,
    end: date | None = None,
    min_samples: int | None = None,
    sync_official: bool = True,
    fetcher: MultiSourcePEFetcher | None = None,
    universe_builder=build_universe,
    output_snapshot: Path | None = None,
    output_csv_under: Path | None = None,
    output_csv_all: Path | None = None,
    output_excel: Path | None = None,
    output_markdown: Path | None = None,
    min_success_ratio: float = 0.5,
) -> dict[str, Any]:
    """执行全流程指数 5 年 PE 分位筛选并原子输出报表与快照。"""
    import os
    import tempfile

    today = bj_today()
    ref_end = end or today
    if ref_end > today:
        raise ValueError(f"截止日期不能晚于今天（{today}）：{ref_end}")
    start, ref_end = window_bounds(ref_end, years=years)

    pe_fetcher = fetcher or MultiSourcePEFetcher()
    universe, catalog_summary = universe_builder(
        mode=universe_mode,
        curated_path=curated_path,
        sync_official=sync_official,
        session=pe_fetcher.session,
    )
    universe = filter_universe(universe, groups=groups, categories=categories, codes=codes)
    if not universe:
        raise ValueError("过滤后的指数池为空，请检查 --group / --category / --codes 参数")

    LOG.info(
        "开始筛选：模式=%s，指数池=%d 只，窗口=%s 至 %s，阈值=< %.1f%%",
        universe_mode,
        len(universe),
        start,
        ref_end,
        threshold,
    )

    records: list[dict[str, Any]] = []
    failures: list[dict[str, str]] = []
    total = len(universe)

    for idx, item in enumerate(universe, 1):
        rec = pe_fetcher.fetch_one(
            item,
            start,
            ref_end,
            today=today,
            threshold=threshold,
            min_samples=min_samples,
        )
        if rec is None:
            failures.append({
                "code": item["code"],
                "name": item["name"],
                "group": item["group"],
                "category": item["category"],
                "reason": "公开数据源未返回有效 5 年 PE 序列",
            })
        else:
            records.append(rec)
            st = rec["stats"]
            if st["under_threshold"]:
                LOG.info(
                    "[%d/%d] ★命中 [%s|%s] %s %s：PE=%.2f，5年分位=%.2f%%（%s，%d条）",
                    idx, total, rec["group"], rec["category"], rec["code"], rec["name"],
                    st["latest_pe"], st["percentile"], rec["source"], st["valid_count"],
                )
        if idx % 20 == 0 or idx == total:
            LOG.info("进度：%d/%d，已获取 %d 只，未覆盖 %d 只", idx, total, len(records), len(failures))

    fresh_count = sum(1 for r in records if not r["stats"]["is_stale"])
    fresh_ratio = fresh_count / total if total else 0.0
    if not fresh_count or (universe_mode == "curated" and not codes and fresh_ratio < min_success_ratio):
        raise RuntimeError(
            f"有效获取比例过低（新鲜 {fresh_count}/{total} = {fresh_ratio:.1%} < {min_success_ratio:.0%}，"
            f"总返回 {len(records)} 只），已停止写入以保留既有快照"
        )

    payload = build_snapshot_payload(
        records,
        start=start,
        end=ref_end,
        years=years,
        threshold=threshold,
        universe_mode=universe_mode,
        catalog_summary=catalog_summary,
        failures=failures,
    )
    check_snapshot(payload)

    # 先将所有目标产物写入同目录临时文件，全部生成成功后再批量原子替换，避免多文件半更新状态
    staged: list[tuple[Path, Path]] = []
    under_items = [it for it in payload["items"] if it["stats"]["under_threshold"]]

    def _stage_path(target: Path) -> Path:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=f".{target.name}-", suffix=".stage", dir=target.parent)
        os.close(fd)
        p = Path(tmp)
        staged.append((p, target))
        return p

    try:
        if output_snapshot is not None:
            atomic_write_json(_stage_path(output_snapshot), payload)
        if output_csv_under is not None:
            export_csv(under_items, _stage_path(output_csv_under))
        if output_csv_all is not None:
            export_csv(payload["items"], _stage_path(output_csv_all))
        if output_excel is not None:
            export_excel(payload, _stage_path(output_excel))
        if output_markdown is not None:
            atomic_write_text(_stage_path(output_markdown), render_markdown_report(payload), encoding="utf-8")

        for tmp_path, target in staged:
            tmp_path.replace(target)
    finally:
        for tmp_path, _ in staged:
            if tmp_path.exists():
                tmp_path.unlink()

    if output_snapshot is not None:
        LOG.info("已写入快照：%s", output_snapshot)
    if output_csv_under is not None:
        LOG.info("已导出低估清单 CSV（%d 只）：%s", len(under_items), output_csv_under)
    if output_csv_all is not None:
        LOG.info("已导出全量指数 CSV（%d 只）：%s", len(payload["items"]), output_csv_all)
    if output_excel is not None:
        LOG.info("已导出 Excel 报告：%s", output_excel)
    if output_markdown is not None:
        LOG.info("已导出 Markdown 报告：%s", output_markdown)

    return payload


def print_terminal_summary(payload: dict[str, Any]) -> None:
    """在终端打印按体系与分类分组的筛选结果摘要。"""
    w = payload["window"]
    s = payload["summary"]
    threshold = w["threshold"]
    under = [it for it in payload["items"] if it["stats"]["under_threshold"]]

    print("=" * 86)
    print(f"指数近 {w['years']} 年市盈率低于 {threshold:g}% 百分位筛选结果")
    print(f"统计窗口：{w['start']} 至 {w['end']} ｜ 最新有效日：{s['latest_data_date']}")
    print(f"评估总数：{s['total_screened']} 只 ｜ 低于 {threshold:g}% 百分位：{s['under_threshold_count']} 只")
    print("=" * 86)
    for g in GROUPS:
        gm = s["by_group"].get(g, {"total": 0, "under": 0})
        g_under = [it for it in under if it["group"] == g]
        print(f"\n【{g}】评估 {gm['total']} 只，命中 {gm['under']} 只：")
        if not g_under:
            print("  （当前无命中指数）")
            continue
        print(f"  {'分类':<6} {'代码':<8} {'简称':<12} {'最新PE':>8} {'5年分位':>8} {'P20':>8} {'中位数':>8} {'样本':>7} {'最新日':<10} 来源")
        for it in sorted(g_under, key=lambda x: (x["stats"]["percentile"], x["code"])):
            st = it["stats"]
            ft = "日" if it["freq"] == "daily" else "周"
            print(
                f"  {it['category']:<6} {it['code']:<8} {it['name']:<12} "
                f"{st['latest_pe']:>8.2f} {st['percentile']:>7.2f}% "
                f"{st['p20']:>8.2f} {st['p50']:>8.2f} "
                f"{st['valid_count']:>5d}{ft} {st['latest_date']:<10} {it['source']}"
            )
    print()


def _parse_csv_arg(values: list[str] | None) -> list[str] | None:
    if not values:
        return None
    out: list[str] = []
    for v in values:
        for part in v.split(","):
            s = part.strip()
            if s:
                out.append(s)
    return out or None


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="按中证指数分类、深证系列、国证跨市场筛选近 5 年市盈率低于 20% 百分位的指数",
    )
    parser.add_argument(
        "--universe",
        choices=("curated", "official-tracked", "official-all"),
        default="curated",
        help="指数池模式：curated（默认主流全分类池+官网目录同步）/ official-tracked（官网全部跟踪指数）/ official-all（官网全量）",
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_UNIVERSE_PATH, help="内置主流指数清单路径")
    parser.add_argument("--group", action="append", help="按体系筛选，支持逗号分隔：中证指数,深证系列,国证跨市场")
    parser.add_argument("--category", action="append", help="按官方分类筛选，如 规模,行业,主题,策略,风格,综合,定制")
    parser.add_argument("--codes", action="append", help="仅筛选指定指数代码，逗号分隔，如 000300,399006")
    parser.add_argument("--years", type=int, default=DEFAULT_YEARS, help="回看年数（默认 5 年）")
    parser.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD, help="PE 百分位上限阈值，默认 20.0（严格小于）")
    parser.add_argument("--end", type=date.fromisoformat, default=None, help="统计截止日 YYYY-MM-DD（默认北京时间今日）")
    parser.add_argument("--interval", type=float, default=0.8, help="请求最小间隔秒数（默认 0.8s，最小 0.3s）")
    parser.add_argument("--enable-csindex", action="store_true", help="启用中证官网历史接口作为兜底通道（低频 6.5s/次）")
    parser.add_argument("--no-catalog-sync", action="store_true", help="跳过中证/国证官网目录实时同步（纯离线分类模式）")
    parser.add_argument("--cache-dir", type=Path, default=Path("data/pe_screener_cache"), help="断点续跑缓存目录")
    parser.add_argument("--no-cache", action="store_true", help="禁用本地缓存，强制重新拉取")
    parser.add_argument("--output", type=Path, default=ROOT / "snapshot.json", help="快照 JSON 输出路径")
    parser.add_argument("--csv-under", type=Path, default=ROOT / "screened_under_20.csv", help="低于阈值指数 CSV 输出路径")
    parser.add_argument("--csv-all", type=Path, default=ROOT / "all_indices_pe.csv", help="全量评估指数 CSV 输出路径")
    parser.add_argument("--excel", type=Path, default=None, help="可选：导出多表 Excel 报告（.xlsx）")
    parser.add_argument("--markdown", type=Path, default=None, help="可选：导出 Markdown 报告（.md）")
    parser.add_argument("--min-success-ratio", type=float, default=0.6, help="保护已有快照的最低抓取成功率（默认 0.6）")
    parser.add_argument("--quiet", action="store_true", help="不在终端打印表格摘要")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if args.interval < 0.3:
        parser.error("--interval 至少为 0.3 秒，避免对公开数据源施压")
    if not 0 < args.threshold <= 100:
        parser.error("--threshold 须在 (0, 100] 之间")
    if not 1 <= args.years <= 30:
        parser.error("--years 须在 1 至 30 之间")

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=[logging.StreamHandler(), logging.FileHandler("run.log", encoding="utf-8")],
    )

    enable_csi = args.enable_csindex or args.universe != "curated"
    fetcher = MultiSourcePEFetcher(
        interval=args.interval,
        enable_csindex=enable_csi,
        cache_dir=args.cache_dir,
        use_cache=not args.no_cache,
    )
    try:
        payload = run_screen(
            universe_mode=args.universe,
            curated_path=args.config,
            groups=_parse_csv_arg(args.group),
            categories=_parse_csv_arg(args.category),
            codes=_parse_csv_arg(args.codes),
            years=args.years,
            threshold=args.threshold,
            end=args.end,
            sync_official=not args.no_catalog_sync,
            fetcher=fetcher,
            output_snapshot=args.output,
            output_csv_under=args.csv_under,
            output_csv_all=args.csv_all,
            output_excel=args.excel,
            output_markdown=args.markdown,
            min_success_ratio=args.min_success_ratio,
        )
        if not args.quiet:
            print_terminal_summary(payload)
        return 0
    except Exception:
        LOG.exception("指数 5 年 PE 筛选失败；未破坏既有快照")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
