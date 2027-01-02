#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""中证指数官网（csindex.com.cn）与国证指数官网（cnindex.com.cn）官方分类目录拉取与筛选池管理。"""
from __future__ import annotations

import json
import logging
import re
from collections import Counter
from pathlib import Path
from typing import Any

import requests

try:
    from .core import CATEGORIES, CNI_TYPE_MAP, CSI_CLASSIFY_SET, GROUPS
except ImportError:
    from core import CATEGORIES, CNI_TYPE_MAP, CSI_CLASSIFY_SET, GROUPS

LOG = logging.getLogger("pe-screener-catalog")

DEFAULT_UNIVERSE_PATH = Path(__file__).resolve().parent / "universe.json"
CSI_CATALOG_URL = "https://www.csindex.com.cn/csindex-home/index-list/query-index-item"
CNI_CATALOG_URL = "https://www.cnindex.com.cn/index/indexList"

USER_AGENT = "Investment-pe-screener/1.0 (+https://github.com/stone7805/Investment)"
CODE_PATTERN = re.compile(r"^[0-9A-Za-z]{4,10}$")


def infer_jcs_codes(code: str, group: str, series: str = "") -> list[str]:
    """根据指数代码与体系推断韭圈儿 index-data 候选接口代码。"""
    c = code.strip().upper()
    if group in ("深证系列", "国证跨市场"):
        if c.startswith("98"):
            return [f"{c}.SZ", f"{c}.CNI"]
        return [f"{c}.SZ", f"{c}.CNI"]
    # 中证指数体系
    if c.startswith(("H", "93")):
        return [f"{c}.CSI"]
    if c.startswith("89"):
        return [f"{c}.BJ", f"{c}.CSI"]
    if c.startswith("399"):
        return [f"{c}.SZ", f"{c}.CSI"]
    if "上证" in series or c.startswith(("0000", "0001", "0006")):
        return [f"{c}.SH", f"{c}.CSI"]
    return [f"{c}.SH", f"{c}.CSI"]


def infer_danjuan_code(code: str, group: str) -> str | None:
    """根据指数代码推断蛋卷基金历史估值代码。"""
    c = code.strip().upper()
    if group in ("深证系列", "国证跨市场"):
        if c.startswith("399"):
            return f"SZ{c}"
        return None
    if c.startswith("399"):
        return f"SZ{c}"
    if c.startswith("000"):
        return f"SH{c}"
    if c.startswith(("H", "93")):
        return f"CSI{c}"
    return None


def load_curated_universe(path: Path = DEFAULT_UNIVERSE_PATH) -> list[dict[str, Any]]:
    """读取并校验本地内置的主流指数清单。"""
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"指数池文件为空或格式错误：{path}")
    seen: set[tuple[str, str]] = set()
    items: list[dict[str, Any]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            raise ValueError("指数池条目必须为 JSON 对象")
        code = str(entry.get("code", "")).strip()
        name = str(entry.get("name", "")).strip()
        group = str(entry.get("group", "")).strip()
        category = str(entry.get("category", "")).strip()
        if not CODE_PATTERN.match(code):
            raise ValueError(f"指数代码无效：{code!r}")
        if not name:
            raise ValueError(f"指数 {code} 名称为空")
        if group not in GROUPS:
            raise ValueError(f"指数 {code} 体系不在允许范围 {GROUPS}：{group!r}")
        if category not in CATEGORIES:
            raise ValueError(f"指数 {code} 分类不在允许范围 {CATEGORIES}：{category!r}")
        key = (group, code)
        if key in seen:
            raise ValueError(f"同体系下指数代码重复：{key}")
        seen.add(key)

        api_codes = entry.get("api_codes")
        if not isinstance(api_codes, list) or not api_codes:
            api_codes = infer_jcs_codes(code, group, str(entry.get("official_series", "")))
        item = {
            "code": code,
            "name": name,
            "group": group,
            "category": category,
            "official_label": str(entry.get("official_label") or category),
            "official_series": str(entry.get("official_series") or group),
            "api_codes": [str(x).strip() for x in api_codes if str(x).strip()],
            "danjuan_code": entry.get("danjuan_code"),
            "csi_supported": bool(entry.get("csi_supported", group == "中证指数")),
            "tracked": bool(entry.get("tracked", True)),
        }
        items.append(item)
    return items


def _parse_optional_float(raw: Any) -> float | None:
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


def fetch_csi_official_catalog(
    session: requests.Session | None = None,
    *,
    timeout: int = 30,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """从中证指数官网拉取全部股票类指数官方分类目录。"""
    sess = session or requests.Session()
    payload = {
        "sorter": {"sortField": "null", "sortOrder": None},
        "pager": {"pageNum": 1, "pageSize": 5000},
        "indexFilter": {},
    }
    resp = sess.post(
        CSI_CATALOG_URL,
        json=payload,
        headers={"User-Agent": USER_AGENT, "Content-Type": "application/json;charset=UTF-8"},
        timeout=timeout,
    )
    resp.raise_for_status()
    body = resp.json()
    rows = body.get("data")
    if not isinstance(rows, list) or not rows:
        raise ValueError("中证官网指数目录返回为空")
    reported_total = body.get("total")
    if reported_total is not None and int(reported_total) > len(rows):
        raise ValueError(f"中证官网指数目录单页截断：返回 {len(rows)} 条 < total {reported_total}，需要分页")

    equity = []
    classify_counter: Counter[str] = Counter()
    tracked_counter: Counter[str] = Counter()
    for row in rows:
        if row.get("assetsClassify") != "股票":
            continue
        code = str(row.get("indexCode") or "").strip()
        name = str(row.get("indexName") or "").strip()
        classify = str(row.get("indexClassify") or "").strip()
        series = str(row.get("indexSeries") or "").strip()
        region = str(row.get("region") or "").strip()
        tracked = row.get("ifTracked") == "是"
        if not code or not name or classify not in CSI_CLASSIFY_SET:
            continue
        classify_counter[classify] += 1
        if tracked:
            tracked_counter[classify] += 1
        equity.append({
            "code": code,
            "name": name,
            "group": "中证指数",
            "category": classify,
            "official_label": f"{series or '中证指数'}-{classify}",
            "official_series": series or "中证系列指数",
            "region": region,
            "tracked": tracked,
            "publish_date": row.get("publishDate"),
            "api_codes": infer_jcs_codes(code, "中证指数", series),
            "danjuan_code": infer_danjuan_code(code, "中证指数"),
            "csi_supported": True,
        })

    summary = {
        "source": "中证指数官网 (csindex.com.cn)",
        "equity_total": len(equity),
        "tracked_total": sum(tracked_counter.values()),
        "by_category": dict(classify_counter),
        "tracked_by_category": dict(tracked_counter),
    }
    return equity, summary


def fetch_cni_official_catalog(
    session: requests.Session | None = None,
    *,
    timeout: int = 30,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """从国证指数官网拉取深证系列（1xx）与国证跨市场（2xx）官方目录。"""
    sess = session or requests.Session()
    resp = sess.get(
        CNI_CATALOG_URL,
        params={"channelCode": "-1", "rows": "2500", "pageNum": "1"},
        headers={"User-Agent": USER_AGENT},
        timeout=timeout,
    )
    resp.raise_for_status()
    body = resp.json()
    data_node = body.get("data") or {}
    rows = data_node.get("rows")
    if not isinstance(rows, list) or not rows:
        raise ValueError("国证官网指数目录返回为空")
    reported_total = data_node.get("total")
    if reported_total is not None and int(reported_total) > len(rows):
        raise ValueError(f"国证官网指数目录单页截断：返回 {len(rows)} 条 < total {reported_total}，需要分页")

    items: list[dict[str, Any]] = []
    sz_counter: Counter[str] = Counter()
    gz_counter: Counter[str] = Counter()
    sz_pe_total = 0
    gz_pe_total = 0
    for row in rows:
        it = str(row.get("indextype") or "").strip()
        if it not in CNI_TYPE_MAP:
            continue
        code = str(row.get("indexcode") or "").strip()
        name = str(row.get("indexname") or "").strip()
        if not code or not name:
            continue
        pe_dyn = _parse_optional_float(row.get("peDynamic"))
        group, category, official_label = CNI_TYPE_MAP[it]
        is_core = str(row.get("indexsource") or "") == "1"
        if group == "深证系列":
            sz_counter[category] += 1
            if pe_dyn is not None:
                sz_pe_total += 1
        else:
            gz_counter[category] += 1
            if pe_dyn is not None:
                gz_pe_total += 1
        items.append({
            "code": code,
            "name": name,
            "group": group,
            "category": category,
            "official_label": official_label,
            "official_series": group,
            "indextype": it,
            "tracked": is_core,
            "latest_pe_official": pe_dyn,
            "api_codes": infer_jcs_codes(code, group),
            "danjuan_code": infer_danjuan_code(code, group),
            "csi_supported": False,
        })

    summary = {
        "source": "国证指数官网 (cnindex.com.cn)",
        "sz_equity_total": sum(sz_counter.values()),
        "gz_equity_total": sum(gz_counter.values()),
        "sz_equity_with_pe": sz_pe_total,
        "gz_equity_with_pe": gz_pe_total,
        "sz_by_category": dict(sz_counter),
        "gz_by_category": dict(gz_counter),
    }
    return items, summary


def build_universe(
    mode: str = "curated",
    *,
    curated_path: Path = DEFAULT_UNIVERSE_PATH,
    sync_official: bool = True,
    session: requests.Session | None = None,
    csi_fetcher=fetch_csi_official_catalog,
    cni_fetcher=fetch_cni_official_catalog,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """按运行模式构建指数池，并与官网官方分类目录核对同步。

    mode:
    - `curated`（默认）：内置主流可投资全分类池 + 在线同步官网官方分类元数据；
    - `official-tracked`：动态拉取中证全部有基金跟踪指数 + 国证官网核心深证系列与国证跨市场；
    - `official-all`：动态拉取中证全部股票指数 + 国证官网全部有 PE 的深证系列与国证跨市场。
    """
    if mode not in ("curated", "official-tracked", "official-all"):
        raise ValueError(f"不支持的指数池模式：{mode!r}")

    curated = load_curated_universe(curated_path)
    curated_by_code = {item["code"]: item for item in curated}

    csi_rows: list[dict[str, Any]] = []
    cni_rows: list[dict[str, Any]] = []
    catalog_summary: dict[str, Any] = {"synced": False}

    need_remote = sync_official or mode != "curated"
    if need_remote:
        try:
            csi_rows, csi_sum = csi_fetcher(session)
            catalog_summary["csi"] = csi_sum
            LOG.info(
                "已同步中证官网目录：股票指数 %d 只（有基金跟踪 %d 只）",
                csi_sum["equity_total"],
                csi_sum["tracked_total"],
            )
        except Exception as exc:
            if mode != "curated":
                raise RuntimeError(f"拉取中证官网官方目录失败：{exc}") from exc
            LOG.warning("中证官网目录同步失败，沿用内置官方分类：%s", exc)

        try:
            cni_rows, cni_sum = cni_fetcher(session)
            catalog_summary["cni"] = cni_sum
            LOG.info(
                "已同步国证官网目录：深证系列 %d 只，国证跨市场 %d 只（含当日 PE）",
                cni_sum["sz_equity_with_pe"],
                cni_sum["gz_equity_with_pe"],
            )
        except Exception as exc:
            if mode != "curated":
                raise RuntimeError(f"拉取国证官网官方目录失败：{exc}") from exc
            LOG.warning("国证官网目录同步失败，沿用内置官方分类：%s", exc)

        catalog_summary["synced"] = bool(csi_rows or cni_rows)

    csi_by_code = {row["code"]: row for row in csi_rows}
    cni_by_code = {row["code"]: row for row in cni_rows}

    if mode == "curated":
        merged: list[dict[str, Any]] = []
        for item in curated:
            copy = dict(item)
            code = copy["code"]
            if copy["group"] == "中证指数" and code in csi_by_code:
                off = csi_by_code[code]
                copy["category"] = off["category"]
                copy["official_label"] = off["official_label"]
                copy["official_series"] = off["official_series"]
                copy["tracked"] = off["tracked"]
            elif copy["group"] in ("深证系列", "国证跨市场") and code in cni_by_code:
                off = cni_by_code[code]
                copy["group"] = off["group"]
                copy["category"] = off["category"]
                copy["official_label"] = off["official_label"]
                copy["tracked"] = off["tracked"]
            merged.append(copy)
        return merged, catalog_summary

    # official-tracked 或 official-all
    selected: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()

    for row in csi_rows:
        if mode == "official-tracked":
            if not row["tracked"] or row.get("region") not in ("境内", "沪深港", "香港"):
                continue
        code = row["code"]
        key = (row["group"], code)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        entry = dict(row)
        if code in curated_by_code and curated_by_code[code]["group"] == "中证指数":
            entry["api_codes"] = curated_by_code[code]["api_codes"]
            if curated_by_code[code].get("danjuan_code"):
                entry["danjuan_code"] = curated_by_code[code]["danjuan_code"]
        selected.append(entry)

    for row in cni_rows:
        if mode == "official-tracked" and not row["tracked"]:
            continue
        code = row["code"]
        # 避免与中证官网 399xxx 指数重复（如 399975、399986 由中证编制）
        if ("中证指数", code) in seen_keys:
            continue
        key = (row["group"], code)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        entry = dict(row)
        if code in curated_by_code and curated_by_code[code]["group"] == row["group"]:
            entry["api_codes"] = curated_by_code[code]["api_codes"]
            if curated_by_code[code].get("danjuan_code"):
                entry["danjuan_code"] = curated_by_code[code]["danjuan_code"]
        selected.append(entry)

    return selected, catalog_summary


def filter_universe(
    items: list[dict[str, Any]],
    *,
    groups: list[str] | None = None,
    categories: list[str] | None = None,
    codes: list[str] | None = None,
) -> list[dict[str, Any]]:
    """按体系、官方分类或代码列表过滤指数池。"""
    out = list(items)
    if groups:
        gset = set(groups)
        invalid = gset - set(GROUPS)
        if invalid:
            raise ValueError(f"未知体系：{sorted(invalid)}；可选：{list(GROUPS)}")
        out = [x for x in out if x["group"] in gset]
    if categories:
        cset = set(categories)
        invalid = cset - set(CATEGORIES)
        if invalid:
            raise ValueError(f"未知分类：{sorted(invalid)}；可选：{list(CATEGORIES)}")
        out = [x for x in out if x["category"] in cset]
    if codes:
        code_set = {c.strip().upper() for c in codes if c.strip()}
        out = [x for x in out if x["code"].upper() in code_set]
    return out
