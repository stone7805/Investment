#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""低频顺序抓取九只指数，校验后原子写入五年相对估值快照。"""
from __future__ import annotations

import argparse
import json
import logging
import os
import random
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path

import pandas as pd

try:
    from .core import (BENCHMARK_CODE, EXPECTED_CODES, bj_today, build_snapshot,
                       check_snapshot, load_config, normalize_index, with_erp)
except ImportError:
    from core import (BENCHMARK_CODE, EXPECTED_CODES, bj_today, build_snapshot,
                      check_snapshot, load_config, normalize_index, with_erp)

LOG = logging.getLogger("relative-valuation-fetch")
URL = "https://pre.jiucaishuo.com/v4/open-ai/index-data"
YIELD_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
SOURCE = "韭圈儿 index-data（公开接口）"
SEED_SOURCE = "用户提供的 CSV（韭圈儿 index-data 历史快照）"
YIELD_SOURCE = "东方财富 RPTA_WEB_TREASURYYIELD / EMM00166466（%）"
YIELD_SEED_SOURCE = "用户提供的 cn_10y.csv（东方财富10年国债收益率历史快照，%）"
HEADER = ["日期", "收盘价", "pe", "pb", "roe"]


class RequestLimited(RuntimeError):
    """服务端拒绝或限流；必须停止本轮，不换身份或代理。"""


class RequestPacer:
    def __init__(self, min_interval: float = 12.0, *, clock=time.monotonic,
                 sleep=time.sleep, jitter=random.uniform):
        if min_interval < 8:
            raise ValueError("最小请求间隔至少 8 秒")
        self.min_interval = min_interval
        self.clock, self.sleep, self.jitter = clock, sleep, jitter
        self.previous = None

    def wait(self):
        if self.previous is not None:
            duration = max(0.0, self.min_interval - (self.clock() - self.previous)) + self.jitter(0, 4)
            LOG.info("请求间隔，等待 %.1f 秒", duration)
            self.sleep(duration)
        self.previous = self.clock()


def fetch_index(code: str, start: date, end: date, pacer: RequestPacer,
                *, timeout: int = 30, retries: int = 3) -> pd.DataFrame:
    """不带登录态/代理/轮换 UA；拒绝和限流直接停止，临时故障有限次退避。"""
    data = json.dumps({"code": code, "start_time": start.isoformat(), "end_time": end.isoformat()}).encode("utf-8")
    headers = {"User-Agent": "Investment-relative-valuation/1.0 (+https://github.com/stone7805/Investment)",
               "Accept": "application/json", "Content-Type": "application/json"}
    last_error = None
    for attempt in range(1, retries + 1):
        pacer.wait()
        LOG.info("获取 %s：%s 至 %s，尝试 %d/%d", code, start, end, attempt, retries)
        try:
            req = urllib.request.Request(URL, data=data, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=timeout) as response:
                content_type = response.headers.get("Content-Type", "")
                if "json" not in content_type.lower():
                    raise RequestLimited(f"{code} 接口返回非 JSON（可能需要人工验证），本次停止")
                raw = response.read(4 * 1024 * 1024 + 1)
            if len(raw) > 4 * 1024 * 1024:
                raise ValueError(f"{code} 响应超过大小上限")
            payload = json.loads(raw.decode("utf-8-sig"))
            if not isinstance(payload, dict):
                raise ValueError(f"{code} 接口返回结构异常")
            status = payload.get("code")
            if status != 0:
                raise RequestLimited(f"{code} 接口非成功状态 {status!r}，本次停止：{str(payload.get('msg', ''))[:100]}")
            table = payload.get("data")
            if not isinstance(table, list) or len(table) < 2 or table[0] != HEADER:
                raise ValueError(f"{code} 接口表头变更或无数据，停止发布")
            if any(not isinstance(row, list) or len(row) != len(HEADER) for row in table[1:]):
                raise ValueError(f"{code} 接口原始行列数异常")
            frame = pd.DataFrame(table[1:], columns=("date", "close", "pe", "pb", "roe"))
            LOG.info("%s 收到 %d 行原始日频记录", code, len(frame))
            return frame
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403, 429):
                raise RequestLimited(f"{code} HTTP {exc.code}，停止更新；不绕过限制") from exc
            last_error = exc
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            last_error = exc
        if attempt < retries:
            pause = (30, 90)[min(attempt - 1, 1)]
            LOG.warning("%s 临时网络故障：%s；退避 %d 秒", code, last_error, pause)
            pacer.sleep(pause)
    raise RuntimeError(f"{code} 网络连续失败：{last_error}") from last_error


def fetch_treasury(start: date, end: date, pacer: RequestPacer, *, timeout: int = 30,
                   retries: int = 3) -> pd.DataFrame:
    """东方财富中国10年国债收益率，分页串行；拒绝/限流立即停止。"""
    records, page, pages, expected_count = [], 1, None, None
    while pages is None or page <= pages:
        params = {"reportName": "RPTA_WEB_TREASURYYIELD", "columns": "ALL",
                  "filter": f"(SOLAR_DATE>='{start}')(SOLAR_DATE<='{end}')",
                  "pageNumber": str(page), "pageSize": "500", "sortTypes": "1",
                  "sortColumns": "SOLAR_DATE", "source": "WEB", "client": "WEB"}
        url = YIELD_URL + "?" + urllib.parse.urlencode(params)
        last_error = None
        for attempt in range(1, retries + 1):
            pacer.wait()
            LOG.info("国债收益率第 %d 页，尝试 %d/%d", page, attempt, retries)
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "Investment-relative-valuation/1.0 (+https://github.com/stone7805/Investment)",
                                                          "Accept": "application/json"}, method="GET")
                with urllib.request.urlopen(req, timeout=timeout) as response:
                    raw = response.read(4 * 1024 * 1024 + 1)
                if len(raw) > 4 * 1024 * 1024:
                    raise ValueError("国债收益率响应超过大小上限")
                payload = json.loads(raw.decode("utf-8-sig"))
                if not isinstance(payload, dict) or not payload.get("success"):
                    raise RequestLimited("国债收益率接口返回错误或访问受限，停止更新")
                result = payload.get("result") or {}
                rows = result.get("data")
                total = int(result.get("pages") or 0)
                if not isinstance(rows, list) or total < 1 or (pages is not None and total != pages):
                    raise ValueError("国债收益率分页信息或字段异常")
                if not rows:
                    raise ValueError(f"国债收益率第 {page}/{total} 页返回空数据")
                raw_count = result.get("count")
                if raw_count is not None:
                    cnt = int(raw_count)
                    if expected_count is not None and cnt != expected_count:
                        raise ValueError(f"国债收益率分页总条数变化：{expected_count} -> {cnt}")
                    expected_count = cnt
                if any(not isinstance(row, dict) or "SOLAR_DATE" not in row or "EMM00166466" not in row for row in rows):
                    raise ValueError("国债收益率字段已变更")
                pages = total
                records.extend(rows)
                LOG.info("国债收益率第 %d/%d 页，收到 %d 条", page, pages, len(rows))
                break
            except urllib.error.HTTPError as exc:
                if exc.code in (401, 403, 429):
                    raise RequestLimited(f"国债收益率 HTTP {exc.code}，停止更新") from exc
                last_error = exc
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
                last_error = exc
            if attempt < retries:
                pacer.sleep((30, 90)[min(attempt - 1, 1)])
        else:
            raise RuntimeError(f"国债收益率连续网络失败：{last_error}") from last_error
        page += 1
    if not records:
        raise ValueError("五年窗口内国债收益率无数据")
    if expected_count is not None and len(records) != expected_count:
        raise ValueError(f"国债收益率总条数不符：预期 {expected_count}，实际 {len(records)}")
    frame = pd.DataFrame(records)
    return frame.rename(columns={"SOLAR_DATE": "date", "EMM00166466": "cn_10y"})[["date", "cn_10y"]]


def _seed(path: Path, code: str, start: date, end: date, max_lag_days: int):
    file = path / f"{code}_index.csv"
    if not file.is_file():
        return None
    frame = pd.read_csv(file, dtype=str, keep_default_na=True)
    clean, meta = normalize_index(frame, code, start, end)
    lag = (end - date.fromisoformat(meta["last_raw"])).days
    if lag < 0 or lag > max_lag_days or any(meta[f"missing_{field}"] >= meta["rows"] for field in ("pe", "pb")):
        LOG.info("%s 本地快照截止 %s，距 %s 相差 %d 天或无有效估值，改用低频更新", code, meta["last_raw"], end, lag)
        return None
    LOG.info("%s 复用已校验的本地快照：%s，%d 条", code, meta["last_raw"], len(clean))
    return frame


def fetch_and_save(config_path: Path, output: Path, *, end: date | None = None,
                   seed_dir: Path | None = None, max_seed_lag: int = 4,
                   fetcher=fetch_index, pacer: RequestPacer | None = None,
                   yield_fetcher=fetch_treasury, yield_seed: Path | None = None) -> dict:
    config = load_config(config_path)
    today = bj_today()
    end = end or today
    if end > today:
        raise ValueError("截止日不能在未来")
    start = (pd.Timestamp(end) - pd.DateOffset(years=5)).date()
    pacer = pacer or RequestPacer()
    frames, sources = {}, {}
    for code in (BENCHMARK_CODE, *EXPECTED_CODES):
        local = _seed(seed_dir, code, start, end, max_seed_lag) if seed_dir else None
        if local is None:
            frames[code] = fetcher(code, start, end, pacer)
            sources[code] = SOURCE
        else:
            frames[code] = local
            sources[code] = SEED_SOURCE
    base = build_snapshot(frames, config, end, sources)
    if yield_seed is not None:
        if not yield_seed.is_file():
            raise ValueError(f"国债收益率本地快照不存在：{yield_seed}")
        yield_frame = pd.read_csv(yield_seed, dtype=str)
        yield_source = YIELD_SEED_SOURCE
    else:
        yield_frame = yield_fetcher(start, end, pacer)
        yield_source = YIELD_SOURCE
    payload = with_erp(base, yield_frame, source=yield_source)
    # 只有指数和国债收益率全部通过完整校验，才原子替换旧快照；随后由部署工作流检查页面。

    output.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix="relative-", suffix=".json", dir=output.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        Path(temp).replace(output)
    finally:
        if Path(temp).exists():
            Path(temp).unlink()
    LOG.info("相对估值快照已生成：%s；八只指数全部校验通过", output)
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description="低频更新八个指数相对沪深300的五年 PE/PB")
    parser.add_argument("--config", type=Path, default=Path("relative_valuation/indexes.json"))
    parser.add_argument("--output", type=Path, default=Path("data/relative_valuation.json"))
    parser.add_argument("--seed-dir", type=Path, default=None, help="可选：可信的原始 CSV 目录；仅最近四天内快照可直接复用")
    parser.add_argument("--yield-seed", type=Path, default=None, help="本地复核用 cn_10y.csv；工作流默认拉取东方财富全五年数据")
    parser.add_argument("--end", type=date.fromisoformat, default=None, help="YYYY-MM-DD，默认今天")
    parser.add_argument("--min-interval", type=float, default=12, help="请求间隔至少八秒，默认 12 秒，另加少量抖动")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(), logging.FileHandler("run.log", encoding="utf-8")])
    if not 8 <= args.min_interval <= 120:
        parser.error("--min-interval 必须在 8 至 120 秒")
    try:
        fetch_and_save(args.config, args.output, end=args.end, seed_dir=args.seed_dir,
                       yield_seed=args.yield_seed, pacer=RequestPacer(args.min_interval))
        return 0
    except Exception:
        LOG.exception("相对估值更新失败；保留旧缓存与线上页面")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
