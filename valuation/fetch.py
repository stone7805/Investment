#!/usr/bin/env python3
"""按白名单从中证指数公开数据获取滚动 PE；全部成功后一次性更新缓存。"""
import argparse
import json
import logging
import math
import os
import re
import tempfile
import time
import urllib.error
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

LOG = logging.getLogger("valuation")
REQUIRED = ["日期", "指数代码", "指数中文简称", "滚动市盈率"]
BJ_TZ = ZoneInfo("Asia/Shanghai")
MAX_STALE_DAYS = 14


def bj_today() -> date:
    return datetime.now(BJ_TZ).date()


def load_config(path: Path):
    items = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(items, list) or not items:
        raise ValueError("指数清单不能为空")
    seen = set()
    for item in items:
        if not isinstance(item, dict) or set(item) != {"code", "name", "category"}:
            raise ValueError("清单每项须包含 code/name/category")
        code = item["code"]
        if not isinstance(code, str) or not re.fullmatch(r"\d{6}", code) or code in seen:
            raise ValueError(f"指数代码无效或重复：{code}")
        if not all(isinstance(item[k], str) and item[k].strip() for k in ("name", "category")):
            raise ValueError(f"指数 {code} 名称/类别为空")
        seen.add(code)
    return items


def normalize(frame: pd.DataFrame, code: str, start: date, end: date, *, max_stale_days: int = MAX_STALE_DAYS):
    missing = set(REQUIRED) - set(frame.columns)
    if missing:
        raise ValueError(f"指数 {code} 缺少列 {sorted(missing)}；接口列：{list(frame.columns)}")
    if frame.empty:
        raise ValueError(f"指数 {code} 无数据")
    raw = frame[REQUIRED].copy()
    raw["日期"] = pd.to_datetime(raw["日期"], errors="raise")
    if raw["日期"].isna().any():
        raise ValueError(f"指数 {code} 存在空日期")
    if (raw["日期"].dt.date > bj_today()).any():
        raise ValueError(f"指数 {code} 包含未来日期")
    raw["指数代码"] = raw["指数代码"].astype(str).str.replace(r"\.0$", "", regex=True)
    if not raw["指数代码"].eq(code).all():
        raise ValueError(f"指数 {code} 接口返回了不同代码")
    if raw["日期"].duplicated().any():
        raise ValueError(f"指数 {code} 存在重复日期")
    pe = pd.to_numeric(raw["滚动市盈率"], errors="raise")
    non_null_pe = pe.dropna()
    if not non_null_pe.empty and not non_null_pe.map(math.isfinite).all():
        raise ValueError(f"指数 {code} 滚动市盈率包含非有限数")
    # 非正 PE（亏损/零值）不作为有效估值参与分位，显性置空
    pe = pe.where(pe > 0, float("nan"))
    raw["滚动市盈率"] = pe
    raw = raw.loc[raw["日期"].dt.date.between(start, end)].sort_values("日期")
    valid = raw.loc[raw["滚动市盈率"].notna()]
    if raw.empty or valid.empty:
        raise ValueError(f"指数 {code} 日期范围内无有效正值 PE")
    latest_valid_day = valid["日期"].iloc[-1].date()
    lag_days = (end - latest_valid_day).days
    if lag_days > max_stale_days:
        raise ValueError(f"指数 {code} 最新有效 PE 日期 {latest_valid_day} 滞后 {lag_days} 天（超过 {max_stale_days} 天过期门禁）")
    return raw


def fetch_all(config: Path, output: Path, years: int = 5, end: date | None = None, fetcher=None):
    if fetcher is None:
        import akshare as ak
        fetcher = getattr(ak, "index_hist_csindex", None)
        if fetcher is None:
            fetcher = getattr(ak, "stock_zh_index_hist_csindex")
    from dateutil.relativedelta import relativedelta
    today = bj_today()
    end = end or today
    start = end - relativedelta(years=years)
    items = load_config(config)
    result = {}
    for item in items:
        code = item["code"]
        LOG.info("获取 %s %s：%s 至 %s", code, item["name"], start, end)
        last_error = None
        for attempt in range(1, 4):
            try:
                frame = fetcher(symbol=code, start_date=start.strftime("%Y%m%d"), end_date=end.strftime("%Y%m%d"))
                clean = normalize(frame, code, start, end)
                rows = [{"date": r["日期"].strftime("%Y-%m-%d"), "pe": None if pd.isna(r["滚动市盈率"]) else float(r["滚动市盈率"])} for _, r in clean.iterrows()]
                valid_rows = [r for r in rows if r["pe"] is not None]
                result[code] = {**item, "rows": rows, "latest": valid_rows[-1]["date"], "valid": len(valid_rows)}
                LOG.info("指数 %s：%d 条，有效 PE %d 条，最新有效日期 %s", code, len(rows), result[code]["valid"], valid_rows[-1]["date"])
                break
            except Exception as exc:
                last_error = exc
                LOG.warning("%s 第 %d 次失败：%s", code, attempt, exc)
                if isinstance(exc, (AttributeError, ValueError, KeyError)):
                    raise RuntimeError(f"指数 {code} 接口字段/数据不匹配，停止重试：{exc}") from exc
                # 明确拒绝/限流时不重试，不更换身份、代理或来源规避限制。
                import requests
                cause = exc
                seen_causes = set()
                while cause is not None and id(cause) not in seen_causes:
                    seen_causes.add(id(cause))
                    status = (cause.response.status_code if isinstance(cause, requests.HTTPError) and cause.response is not None
                              else cause.code if isinstance(cause, urllib.error.HTTPError) else None)
                    if status in (401, 403, 429):
                        raise RuntimeError(f"指数 {code} 请求受限（HTTP {status}）；本次停止") from exc
                    cause = cause.__cause__ or cause.__context__
                if attempt < 3:
                    time.sleep((12, 30)[attempt - 1])
        else:
            raise RuntimeError(f"指数 {code} 连续失败：{last_error}") from last_error
        # 指数接口按清单串行，每个代码之间留出明显间隔。
        if item is not items[-1]:
            time.sleep(8)
    payload = {"generated_at": today.isoformat(), "start": start.isoformat(), "end": end.isoformat(), "indexes": result}
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix="valuation-", suffix=".json", dir=output.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        os.chmod(temp, 0o644)
        Path(temp).replace(output)
    finally:
        if Path(temp).exists():
            Path(temp).unlink()
    LOG.info("写入缓存 %s", output)


def main():
    parser = argparse.ArgumentParser(description="更新预设指数滚动市盈率")
    parser.add_argument("--config", type=Path, default=Path("valuation/indexes.json"))
    parser.add_argument("--output", type=Path, default=Path("data/valuation.json"))
    parser.add_argument("--years", type=int, default=5)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=[logging.StreamHandler(), logging.FileHandler("run.log", encoding="utf-8")])
    if not 1 <= args.years <= 30:
        parser.error("--years 必须为 1 至 30")
    try:
        fetch_all(args.config, args.output, args.years)
        return 0
    except Exception:
        LOG.exception("估值更新失败；不会写入不完整缓存")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
