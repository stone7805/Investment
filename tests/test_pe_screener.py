# -*- coding: utf-8 -*-
"""指数 5 年市盈率分位筛选模块离线单测：零外网依赖，覆盖统计口径、多源熔断、缓存、导出与页面注入。

运行：python -m unittest tests.test_pe_screener -v
"""
from __future__ import annotations

import csv
import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

from pe_screener.build import MARKER, build
from pe_screener.catalog import (
    DEFAULT_UNIVERSE_PATH,
    build_universe,
    filter_universe,
    load_curated_universe,
)
from pe_screener.core import (
    GROUPS,
    build_snapshot_payload,
    check_snapshot,
    compute_pe_stats,
    downsample_series,
    export_csv,
    export_excel,
    normalize_pe_series,
    quantile_linear,
    render_markdown_report,
    window_bounds,
)
from pe_screener.fetch import (
    ChannelLimitedError,
    MultiSourcePEFetcher,
    Pacer,
    run_screen,
)

ROOT = Path(__file__).resolve().parents[1]
REPO_SNAPSHOT = ROOT / "pe_screener" / "snapshot.json"
REPO_CSV_UNDER = ROOT / "pe_screener" / "screened_under_20.csv"


def _make_daily_rows(
    end: date = date(2026, 12, 30),
    count: int = 100,
    latest_pe: float = 10.5,
) -> list[tuple[str, float | None]]:
    days = pd.bdate_range(end=end, periods=count)
    rows: list[tuple[str, float | None]] = []
    for i, ts in enumerate(days):
        if i == count - 1:
            rows.append((ts.date().isoformat(), latest_pe))
        else:
            # 10.0, 10.2, 10.4 ... 线性分布便于检验分位
            rows.append((ts.date().isoformat(), round(10.0 + i * 0.2, 4)))
    return rows


class CoreStatsTests(unittest.TestCase):
    def test_window_bounds_and_quantile_linear(self):
        start, end = window_bounds(date(2026, 12, 31), years=5)
        self.assertEqual(start, date(2021, 12, 31))
        self.assertEqual(end, date(2026, 12, 31))
        self.assertAlmostEqual(quantile_linear([10.0, 20.0, 30.0, 40.0, 50.0], 0.2), 18.0)
        self.assertAlmostEqual(quantile_linear([10.0, 20.0, 30.0, 40.0, 50.0], 0.5), 30.0)
        with self.assertRaises(ValueError):
            window_bounds(date(2026, 12, 31), years=0)

    def test_normalize_excludes_nonpositive_and_validates_duplicates(self):
        end = date(2026, 12, 30)
        start = date(2021, 12, 30)
        raw = [
            ("2021-12-29", 15.0),  # 窗口外
            ("2026-12-25", None),  # 缺失
            ("2026-12-28", -5.2),  # 负值剔除
            ("2026-12-29", 0.0),   # 零值剔除
            ("2026-12-30", 14.5),
            ("2026-12-30", 14.5),  # 完全重复允许去重
        ]
        valid, audit = normalize_pe_series(raw, "000300", start, end, today=date(2026, 12, 31))
        self.assertEqual(valid, [("2026-12-30", 14.5)])
        self.assertEqual(audit, {"total_rows": 4, "valid_count": 1, "missing_count": 3})

        # 冲突同日拒绝
        with self.assertRaisesRegex(ValueError, "冲突"):
            normalize_pe_series(
                [("2026-12-30", 14.5), ("2026-12-30", 15.0)],
                "000300", start, end, today=date(2026, 12, 31),
            )
        # 未来日期拒绝
        with self.assertRaisesRegex(ValueError, "未来"):
            normalize_pe_series(
                [("2027-01-05", 14.5)],
                "000300", start, date(2027, 1, 10), today=date(2026, 12, 31),
            )
        # 非有限数拒绝
        with self.assertRaisesRegex(ValueError, "非有限"):
            normalize_pe_series(
                [("2026-12-30", float("inf"))],
                "000300", start, end, today=date(2026, 12, 31),
            )

    def test_percentile_strict_under_20_and_stale_gate(self):
        end = date(2026, 12, 30)
        start = date(2021, 12, 30)
        # 构造恰好 100 个点：1..100，最新值设为 19 -> 分位 19.0% (<20%)
        days = pd.bdate_range(end=end, periods=100)
        rows_19 = [(ts.date().isoformat(), float(i + 1)) for i, ts in enumerate(days[:-1])] + [(end.isoformat(), 19.0)]
        valid, audit = normalize_pe_series(rows_19, "TEST1", start, end, today=end)
        stats_19 = compute_pe_stats(valid, audit, end=end, freq="daily", threshold=20.0)
        self.assertAlmostEqual(stats_19["percentile"], 20.0)  # 1..19 共 19 个 + 自身 19 = 20/100 = 20.0%
        self.assertFalse(stats_19["under_threshold"])  # 严格小于 20%

        rows_18 = [(ts.date().isoformat(), float(i + 1)) for i, ts in enumerate(days[:-1])] + [(end.isoformat(), 18.0)]
        valid2, audit2 = normalize_pe_series(rows_18, "TEST2", start, end, today=end)
        stats_18 = compute_pe_stats(valid2, audit2, end=end, freq="daily", threshold=20.0)
        self.assertAlmostEqual(stats_18["percentile"], 19.0)
        self.assertTrue(stats_18["under_threshold"])

        # 过期数据 (>14天) 不得计入低于阈值命中
        stale_stats = compute_pe_stats(
            valid2, audit2, end=end + timedelta(days=20), freq="daily", threshold=20.0
        )
        self.assertTrue(stale_stats["is_stale"])
        self.assertFalse(stale_stats["under_threshold"])

    def test_downsample_preserves_exact_endpoints(self):
        rows = _make_daily_rows(end=date(2026, 12, 30), count=500, latest_pe=12.345)
        valid = [(d, float(v)) for d, v in rows if v is not None]
        sampled = downsample_series(valid, max_points=300)
        self.assertLessEqual(len(sampled), 200)
        self.assertEqual(sampled[0][0], valid[0][0])
        self.assertEqual(sampled[-1][0], valid[-1][0])
        self.assertAlmostEqual(sampled[-1][1], 12.345, places=3)


class CatalogAndFetcherTests(unittest.TestCase):
    def test_curated_universe_covers_all_three_systems(self):
        items = load_curated_universe(DEFAULT_UNIVERSE_PATH)
        self.assertGreaterEqual(len(items), 80)
        groups = {it["group"] for it in items}
        self.assertEqual(groups, set(GROUPS))
        csi_cats = {it["category"] for it in items if it["group"] == "中证指数"}
        self.assertTrue({"规模", "行业", "主题", "策略", "风格", "综合"}.issubset(csi_cats))

    def test_build_universe_syncs_official_classifications_and_filters(self):
        fake_csi = ([{
            "code": "000300", "name": "沪深300", "group": "中证指数", "category": "规模",
            "official_label": "中证系列指数-规模", "official_series": "中证系列指数",
            "region": "境内", "tracked": True, "api_codes": ["000300.SH"],
            "danjuan_code": "SH000300", "csi_supported": True,
        }], {"equity_total": 1880, "tracked_total": 420})
        fake_cni = ([{
            "code": "399006", "name": "创业板指", "group": "深证系列", "category": "规模",
            "official_label": "深证指数-规模指数", "official_series": "深证系列",
            "tracked": True, "api_codes": ["399006.SZ"], "danjuan_code": "SZ399006",
            "csi_supported": False,
        }, {
            "code": "399303", "name": "国证2000", "group": "国证跨市场", "category": "规模",
            "official_label": "国证指数-规模指数", "official_series": "国证跨市场",
            "tracked": True, "api_codes": ["399303.SZ"], "danjuan_code": None,
            "csi_supported": False,
        }], {"sz_equity_with_pe": 501, "gz_equity_with_pe": 338})

        uni, summary = build_universe(
            mode="official-tracked",
            csi_fetcher=lambda _s: fake_csi,
            cni_fetcher=lambda _s: fake_cni,
        )
        self.assertTrue(summary["synced"])
        self.assertEqual([x["code"] for x in uni], ["000300", "399006", "399303"])
        self.assertEqual(len(filter_universe(uni, groups=["深证系列"])), 1)
        self.assertEqual(len(filter_universe(uni, categories=["规模"])), 3)
        with self.assertRaises(ValueError):
            filter_universe(uni, groups=["未知体系"])

    def test_circuit_breaker_fallback_and_cache(self):
        end = date(2026, 12, 30)
        start = date(2021, 12, 30)
        dj_calls = []

        def broken_jcs(*_args, **_kwargs):
            raise ChannelLimitedError("HTTP 429")

        def ok_dj(dj_code, *_args, **_kwargs):
            dj_calls.append(dj_code)
            return _make_daily_rows(end=end, count=80, latest_pe=10.5)

        item = {
            "code": "399417", "name": "新能源车", "group": "国证跨市场", "category": "主题",
            "official_label": "国证指数-主题指数", "official_series": "国证跨市场",
            "api_codes": ["399417.SZ"], "danjuan_code": "SZ399417",
            "csi_supported": False, "tracked": True,
        }
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp) / "cache"
            fetcher = MultiSourcePEFetcher(
                interval=0.0,
                cache_dir=cache_dir,
                use_cache=True,
                jcs_fn=broken_jcs,
                dj_fn=ok_dj,
            )
            rec = fetcher.fetch_one(item, start, end, today=end, threshold=20.0)
            self.assertIsNotNone(rec)
            assert rec is not None
            self.assertIn("jiucaishuo", fetcher.tripped)
            self.assertEqual(rec["source"], "蛋卷基金")
            self.assertTrue(rec["stats"]["under_threshold"])
            self.assertEqual(len(dj_calls), 1)

            # 第二次命中缓存，不再请求上游
            rec2 = fetcher.fetch_one(item, start, end, today=end, threshold=20.0)
            self.assertIsNotNone(rec2)
            self.assertEqual(len(dj_calls), 1)

    def test_run_screen_exports_and_low_success_preserves_old_snapshot(self):
        end = date(2026, 12, 30)
        sample_rows_low = _make_daily_rows(end=end, count=100, latest_pe=10.5)
        sample_rows_high = _make_daily_rows(end=end, count=100, latest_pe=28.0)

        fake_universe = [
            {"code": "000688", "name": "科创50", "group": "中证指数", "category": "规模",
             "official_label": "上证系列指数-规模", "official_series": "上证系列指数",
             "api_codes": ["000688.SH"], "danjuan_code": None, "csi_supported": True, "tracked": True},
            {"code": "399006", "name": "创业板指", "group": "深证系列", "category": "规模",
             "official_label": "深证指数-规模指数", "official_series": "深证系列",
             "api_codes": ["399006.SZ"], "danjuan_code": None, "csi_supported": False, "tracked": True},
            {"code": "399303", "name": "国证2000", "group": "国证跨市场", "category": "规模",
             "official_label": "国证指数-规模指数", "official_series": "国证跨市场",
             "api_codes": ["399303.SZ"], "danjuan_code": None, "csi_supported": False, "tracked": True},
        ]

        def fake_jcs(api_code, *_args, **_kwargs):
            return sample_rows_low if api_code in ("000688.SH", "399006.SZ") else sample_rows_high

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snap = root / "snapshot.json"
            csv_u = root / "under.csv"
            csv_a = root / "all.csv"
            xlsx = root / "report.xlsx"
            md = root / "report.md"
            html = root / "pe_screener.html"

            class _NoopLegu:
                def fetch_pe(self, *_a, **_k):
                    return []

            fetcher = MultiSourcePEFetcher(
                interval=0.0,
                use_cache=False,
                jcs_fn=fake_jcs,
                dj_fn=lambda *_a, **_k: [],
                csi_fn=lambda *_a, **_k: [],
                legu_client=_NoopLegu(),  # type: ignore[arg-type]
            )
            payload = run_screen(
                universe_mode="curated",
                end=end,
                fetcher=fetcher,
                universe_builder=lambda **_kw: (fake_universe, {"synced": False}),
                output_snapshot=snap,
                output_csv_under=csv_u,
                output_csv_all=csv_a,
                output_excel=xlsx,
                output_markdown=md,
            )
            self.assertEqual(payload["summary"]["total_screened"], 3)
            self.assertEqual(payload["summary"]["under_threshold_count"], 2)
            self.assertTrue(csv_u.is_file() and csv_a.is_file() and xlsx.is_file() and md.is_file())
            with csv_u.open("r", encoding="utf-8-sig") as fh:
                rows = list(csv.DictReader(fh))
            self.assertEqual(len(rows), 2)
            md_text = md.read_text(encoding="utf-8")
            self.assertIn("科创50", md_text)
            self.assertIn("创业板指", md_text)
            self.assertNotIn("| `399303` |", md_text)

            # 构建网页并测试篡改门禁
            build(snap, html)
            rendered = html.read_text(encoding="utf-8")
            self.assertNotIn(MARKER, rendered)
            self.assertIn("科创50", rendered)

            # 篡改快照后 build 必须报错且保留旧 HTML
            before_html = html.read_bytes()
            bad = json.loads(snap.read_text(encoding="utf-8"))
            bad["summary"]["under_threshold_count"] = 99
            snap.write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "不一致"):
                build(snap, html)
            self.assertEqual(html.read_bytes(), before_html)

            # 全部抓取失败时不得破坏已有文件
            snap.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            before_snap = snap.read_bytes()
            dead_fetcher = MultiSourcePEFetcher(
                interval=0.0,
                use_cache=False,
                jcs_fn=lambda *_a, **_k: [],
                dj_fn=lambda *_a, **_k: [],
                csi_fn=lambda *_a, **_k: [],
                legu_client=_NoopLegu(),  # type: ignore[arg-type]
            )
            with self.assertRaisesRegex(RuntimeError, "有效获取比例过低"):
                run_screen(
                    universe_mode="curated",
                    end=end,
                    fetcher=dead_fetcher,
                    universe_builder=lambda **_kw: (fake_universe, {"synced": False}),
                    output_snapshot=snap,
                )
            self.assertEqual(snap.read_bytes(), before_snap)

    def test_stale_only_results_rejected_and_rounding_boundary_consistent(self):
        end = date(2026, 12, 30)
        stale_end = date(2025, 5, 21)
        stale_rows = _make_daily_rows(end=stale_end, count=100, latest_pe=10.5)
        fake_universe = [
            {"code": "000300", "name": "沪深300", "group": "中证指数", "category": "规模",
             "official_label": "中证-规模", "official_series": "中证系列",
             "api_codes": ["000300.SH"], "danjuan_code": None, "csi_supported": False, "tracked": True},
        ]

        class _NoopLegu:
            def fetch_pe(self, *_a, **_k):
                return []

        # H7: 100% 过期数据不得通过成功率门禁并覆写线上快照
        with tempfile.TemporaryDirectory() as tmp:
            snap = Path(tmp) / "snapshot.json"
            csv_u = Path(tmp) / "under.csv"
            snap.write_text('{"keep":"old"}', encoding="utf-8")
            csv_u.write_text("old-under\n", encoding="utf-8")
            fetcher = MultiSourcePEFetcher(
                interval=0.0, use_cache=False,
                jcs_fn=lambda *_a, **_k: stale_rows,
                dj_fn=lambda *_a, **_k: [],
                csi_fn=lambda *_a, **_k: [],
                legu_client=_NoopLegu(),  # type: ignore[arg-type]
            )
            with self.assertRaisesRegex(RuntimeError, "新鲜|有效获取比例过低"):
                run_screen(
                    universe_mode="curated",
                    end=end,
                    fetcher=fetcher,
                    universe_builder=lambda **_kw: (fake_universe, {"synced": False}),
                    output_snapshot=snap,
                    output_csv_under=csv_u,
                )
            self.assertEqual(snap.read_text(encoding="utf-8"), '{"keep":"old"}')
            self.assertEqual(csv_u.read_text(encoding="utf-8"), "old-under\n")

        # H8: 分位四舍五入边界（n=4001, k=800 -> 19.995001% 四舍五入为 20.0）不得触发 check_snapshot 崩溃
        days = pd.bdate_range(end=end, periods=4001)
        vals = [float(i + 1) for i in range(4000)] + [800.0]
        valid = [(ts.date().isoformat(), v) for ts, v in zip(days, vals)]
        audit = {"total_rows": 4001, "valid_count": 4001, "missing_count": 0}
        stats = compute_pe_stats(valid, audit, end=end, freq="daily", threshold=20.0)
        rec = {
            "code": "000300", "name": "沪深300", "group": "中证指数", "category": "规模",
            "official_label": "中证-规模", "official_series": "中证", "tracked": True,
            "source": "韭圈儿", "freq": "daily", "api_code": "000300.SH",
            "stats": stats, "series": downsample_series(valid),
        }
        payload = build_snapshot_payload([rec], start=days[0].date(), end=end, years=16, threshold=20.0)
        check_snapshot(payload)

    def test_cache_preserves_audit_isolates_group_and_invalidates_stale_or_preclose(self):
        from datetime import datetime
        from unittest import mock
        from zoneinfo import ZoneInfo

        bj = ZoneInfo("Asia/Shanghai")
        end = date(2026, 12, 30)
        start = date(2021, 12, 30)

        # 构造含 5 条缺失/负值的原始序列
        raw_t_minus_1 = _make_daily_rows(end=date(2026, 12, 29), count=100, latest_pe=19.95)
        for i in range(5):
            raw_t_minus_1[i] = (raw_t_minus_1[i][0], -1.0 if i % 2 else None)
        raw_t = raw_t_minus_1 + [("2026-12-30", 12.0)]

        item_csi = {
            "code": "399975", "name": "证券公司", "group": "中证指数", "category": "行业",
            "official_label": "中证-行业", "official_series": "中证",
            "api_codes": ["399975.CSI"], "danjuan_code": None, "csi_supported": False, "tracked": True,
        }
        item_sz = {
            "code": "399975", "name": "证券公司深证", "group": "深证系列", "category": "行业",
            "official_label": "深证-行业", "official_series": "深证",
            "api_codes": ["399975.SZ"], "danjuan_code": None, "csi_supported": False, "tracked": True,
        }

        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp) / "cache"
            calls = []

            def jcs_seq(api_code, *_a, **_k):
                calls.append(api_code)
                if api_code == "399975.SZ":
                    return _make_daily_rows(end=end, count=100, latest_pe=29.95)
                # 第 1 次（盘前 09:17）返回至 T-1，第 2 次（盘后 15:37）返回至 T
                return raw_t_minus_1 if calls.count("399975.CSI") == 1 else raw_t

            fetcher = MultiSourcePEFetcher(interval=0.0, cache_dir=cache_dir, use_cache=True, jcs_fn=jcs_seq)

            # 1) 盘前 09:17 抓取 T-1 数据
            with mock.patch("pe_screener.fetch._bj_now", return_value=datetime(2026, 12, 30, 9, 17, tzinfo=bj)):
                r_pre = fetcher.fetch_one(item_csi, start, end, today=end, threshold=20.0)
            assert r_pre is not None
            self.assertEqual(r_pre["stats"]["missing_count"], 5)
            self.assertEqual(r_pre["stats"]["total_rows"], 100)

            # 2) 盘前二次重跑命中缓存：必须保留 missing_count=5 与 total_rows=100
            with mock.patch("pe_screener.fetch._bj_now", return_value=datetime(2026, 12, 30, 10, 0, tzinfo=bj)):
                r_pre2 = fetcher.fetch_one(item_csi, start, end, today=end, threshold=20.0)
            assert r_pre2 is not None
            self.assertEqual(calls.count("399975.CSI"), 1)
            self.assertEqual(r_pre2["stats"]["missing_count"], 5)
            self.assertEqual(r_pre2["stats"]["total_rows"], 100)

            # 3) 盘后 15:37 重跑：盘前缓存（latest_date < end）必须失效并拉取当日收盘新数据
            with mock.patch("pe_screener.fetch._bj_now", return_value=datetime(2026, 12, 30, 15, 37, tzinfo=bj)):
                r_post = fetcher.fetch_one(item_csi, start, end, today=end, threshold=20.0)
            assert r_post is not None
            self.assertEqual(calls.count("399975.CSI"), 2)
            self.assertEqual(r_post["stats"]["latest_date"], "2026-12-30")
            self.assertEqual(r_post["stats"]["latest_pe"], 12.0)

            # 4) 不同 group 同 code 不得缓存碰撞
            with mock.patch("pe_screener.fetch._bj_now", return_value=datetime(2026, 12, 30, 15, 37, tzinfo=bj)):
                r_sz = fetcher.fetch_one(item_sz, start, end, today=end, threshold=20.0)
            assert r_sz is not None
            self.assertEqual(r_sz["api_code"], "399975.SZ")
            self.assertAlmostEqual(r_sz["stats"]["latest_pe"], 29.95, places=2)

            # 5) 过期缓存（lag > 14d）不得直接返回，必须重新请求上游
            stale_cache = fetcher._cache_path(item_csi, start, end)
            assert stale_cache is not None
            stale_cache.write_text(json.dumps({
                "source": "韭圈儿", "freq": "daily", "api_code": "399975.CSI",
                "rows": [[d, v] for d, v in _make_daily_rows(end=date(2025, 5, 21), count=80, latest_pe=15.0)],
            }), encoding="utf-8")
            with mock.patch("pe_screener.fetch._bj_now", return_value=datetime(2026, 12, 30, 15, 40, tzinfo=bj)):
                r_refreshed = fetcher.fetch_one(item_csi, start, end, today=end, threshold=20.0)
            assert r_refreshed is not None
            self.assertEqual(calls.count("399975.CSI"), 3)
            self.assertEqual(r_refreshed["stats"]["latest_date"], "2026-12-30")

    def test_non_numeric_dash_catalog_truncation_danjuan_window_lf_and_atomic_staging(self):
        from unittest import mock
        from pe_screener.catalog import fetch_cni_official_catalog
        from pe_screener.fetch import fetch_danjuan_pe, fetch_jiucaishuo_pe

        # M4-1: 韭圈儿单行 '-' 转为 None，不炸毁整只指数
        fake_jcs_resp = mock.Mock(status_code=200, headers={"Content-Type": "application/json"})
        fake_jcs_resp.raise_for_status.return_value = None
        fake_jcs_resp.json.return_value = {
            "code": 0,
            "data": [["日期", "收盘价", "pe", "pb", "roe"],
                     ["2026-12-30", 3900, "-", 1.3, 0.1],
                     ["2026-12-31", 3910, 12.5, 1.3, 0.1]],
        }
        sess = mock.Mock()
        sess.post.return_value = fake_jcs_resp
        rows = fetch_jiucaishuo_pe("000300.SH", date(2026, 1, 1), date(2026, 12, 31), sess, Pacer(0.0))
        self.assertEqual(rows, [("2026-12-30", None), ("2026-12-31", 12.5)])

        # M4-2: 国证目录 peDynamic='-' 不崩溃，且 total > len(rows) 必须显性报错防止静默截断
        fake_cni_dash = mock.Mock(status_code=200)
        fake_cni_dash.raise_for_status.return_value = None
        fake_cni_dash.json.return_value = {
            "data": {"total": 1, "rows": [{"indextype": "100", "indexcode": "399006", "indexname": "创业板指", "peDynamic": "-"}]}
        }
        sess_cni = mock.Mock()
        sess_cni.get.return_value = fake_cni_dash
        cni_items, _ = fetch_cni_official_catalog(sess_cni)
        self.assertEqual(len(cni_items), 1)
        self.assertIsNone(cni_items[0]["latest_pe_official"])

        fake_cni_trunc = mock.Mock(status_code=200)
        fake_cni_trunc.raise_for_status.return_value = None
        fake_cni_trunc.json.return_value = {
            "data": {"total": 3200, "rows": [{"indextype": "100", "indexcode": "399006", "indexname": "创业板指", "peDynamic": 25.0}]}
        }
        sess_cni.get.return_value = fake_cni_trunc
        with self.assertRaisesRegex(ValueError, "截断|分页"):
            fetch_cni_official_catalog(sess_cni)

        # M4-3: 蛋卷 10 年窗口不得写死 day='5y'
        seen_params = []
        def fake_dj_get(url, params=None, **kwargs):
            seen_params.append(dict(params or {}))
            r = mock.Mock(status_code=200, headers={"Content-Type": "application/json"})
            r.raise_for_status.return_value = None
            r.json.return_value = {"data": {"index_eva_pe_growths": []}}
            return r
        sess_dj = mock.Mock()
        sess_dj.get.side_effect = fake_dj_get
        fetch_danjuan_pe("SH000300", date(2016, 12, 31), date(2026, 12, 31), sess_dj, Pacer(0.0))
        self.assertIn(seen_params[0]["day"], ("10y", "all"))

        # M7/M8: export_csv 使用 LF、build_snapshot_payload 确定性、run_screen 多文件写失败不破坏 snapshot.json
        end = date(2026, 12, 30)
        sample = _make_daily_rows(end=end, count=100, latest_pe=10.5)
        valid, audit = normalize_pe_series(sample, "000300", date(2021, 12, 30), end, today=end)
        rec = {
            "code": "000300", "name": "沪深300", "group": "中证指数", "category": "规模",
            "official_label": "中证-规模", "official_series": "中证", "tracked": True,
            "source": "韭圈儿", "freq": "daily", "api_code": "000300.SH",
            "stats": compute_pe_stats(valid, audit, end=end, freq="daily", threshold=20.0),
            "series": downsample_series(valid),
        }
        p1 = build_snapshot_payload([rec], start=date(2021, 12, 30), end=end)
        p2 = build_snapshot_payload([rec], start=date(2021, 12, 30), end=end)
        self.assertEqual(p1["generated_at"], p2["generated_at"])
        self.assertEqual(p1["generated_at"], p1["summary"]["latest_data_date"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            csv_p = root / "out.csv"
            export_csv([rec], csv_p)
            self.assertNotIn(b"\r\n", csv_p.read_bytes())

            snap = root / "snapshot.json"
            csv_u = root / "under.csv"
            csv_a = root / "all.csv"
            snap.write_text('{"old":true}', encoding="utf-8")
            csv_a.write_text("old-all\n", encoding="utf-8")

            class _NoopLegu:
                def fetch_pe(self, *_a, **_k):
                    return []

            fetcher = MultiSourcePEFetcher(
                interval=0.0, use_cache=False,
                jcs_fn=lambda *_a, **_k: sample,
                dj_fn=lambda *_a, **_k: [],
                csi_fn=lambda *_a, **_k: [],
                legu_client=_NoopLegu(),  # type: ignore[arg-type]
            )
            fake_uni = [{"code": "000300", "name": "沪深300", "group": "中证指数", "category": "规模",
                         "official_label": "中证-规模", "official_series": "中证",
                         "api_codes": ["000300.SH"], "danjuan_code": None, "csi_supported": False, "tracked": True}]
            orig_export = export_csv
            def flaky_export(items, path):
                if Path(path).name == "all.csv" or "all.csv" in str(path):
                    raise OSError("disk full")
                return orig_export(items, path)

            with mock.patch("pe_screener.fetch.export_csv", side_effect=flaky_export):
                with self.assertRaises(OSError):
                    run_screen(
                        universe_mode="curated", end=end, fetcher=fetcher,
                        universe_builder=lambda **_kw: (fake_uni, {"synced": False}),
                        output_snapshot=snap, output_csv_under=csv_u, output_csv_all=csv_a,
                    )
            # 写 all.csv 失败时 snapshot.json 必须保持原状，不得产生新 JSON + 旧 CSV 撕裂
            self.assertEqual(snap.read_text(encoding="utf-8"), '{"old":true}')
            self.assertEqual(csv_a.read_text(encoding="utf-8"), "old-all\n")



class RepoSnapshotIntegrityTests(unittest.TestCase):
    def test_committed_snapshot_and_html_build(self):
        if not REPO_SNAPSHOT.is_file():
            self.skipTest("仓库尚未生成 pe_screener/snapshot.json")
        payload = json.loads(REPO_SNAPSHOT.read_text(encoding="utf-8"))
        check_snapshot(payload)
        self.assertGreaterEqual(payload["summary"]["total_screened"], 80)
        self.assertEqual(set(payload["summary"]["by_group"].keys()), set(GROUPS))
        for g in GROUPS:
            self.assertGreater(payload["summary"]["by_group"][g]["total"], 0)
        if REPO_CSV_UNDER.is_file():
            with REPO_CSV_UNDER.open("r", encoding="utf-8-sig") as fh:
                csv_rows = list(csv.DictReader(fh))
            self.assertEqual(len(csv_rows), payload["summary"]["under_threshold_count"])
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "pe_screener.html"
            build(REPO_SNAPSHOT, out)
            text = out.read_text(encoding="utf-8")
            self.assertNotIn(MARKER, text)
            self.assertIn(payload["summary"]["latest_data_date"], text)


if __name__ == "__main__":
    unittest.main()
