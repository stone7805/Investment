# -*- coding: utf-8 -*-
"""大盘拥挤度风险观测指标离线单测：零外网依赖，覆盖抓取解析、缺口感知均线、校验门禁与页面注入。

运行：python -m unittest tests.test_congestion -v
"""
from __future__ import annotations

import csv
from datetime import date, datetime, timedelta
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from congestion.build import (
    MARKER,
    build,
    classify_status,
    find_gap_ranges,
    gap_aware_ma,
    load_payload,
    quantile_linear,
)
from congestion.fetch import (
    INDEX_CODES,
    INDEX_COLS,
    MARKET_KEYS,
    SNAPSHOT_COLS,
    RateLimitError,
    _request_with_retry,
    bj_today,
    extract_csrf,
    fetch_index_closes,
    import_local_csv,
    legu_token,
    merge_market_series,
    normalize_pct,
    parse_api_items,
    parse_html_table,
    read_snapshot,
    run,
    validate_record,
    write_snapshot,
)
from congestion.make_chart import resolve_index_code

ROOT = Path(__file__).resolve().parents[1]
REPO_SNAPSHOT = ROOT / "congestion" / "snapshot.csv"
REPO_INDEX_SNAPSHOT = ROOT / "congestion" / "index_snapshot.csv"
BJ = ZoneInfo("Asia/Shanghai")


class FetchUnitTests(unittest.TestCase):
    def test_legu_token_and_bj_timezone(self):
        d = date(2026, 12, 25)
        self.assertEqual(legu_token(d), hashlib.md5(b"2026-12-25").hexdigest())
        # UTC 2026-12-25 18:00 == 北京时间 2026-12-26 02:00
        utc_dt = datetime(2026, 12, 25, 18, 0, tzinfo=ZoneInfo("UTC"))
        self.assertEqual(bj_today(utc_dt), date(2026, 12, 26))

    def test_extract_csrf_attribute_order_independent(self):
        html1 = '<meta name="_csrf" content="abc-123"/><meta name="_csrf_header" content="X-CUSTOM-CSRF"/>'
        self.assertEqual(extract_csrf(html1), ("abc-123", "X-CUSTOM-CSRF"))
        html2 = '<meta content="xyz-999" name="_csrf" />'
        self.assertEqual(extract_csrf(html2), ("xyz-999", "X-CSRF-TOKEN"))
        self.assertEqual(extract_csrf("<html></html>"), (None, "X-CSRF-TOKEN"))

    def test_normalize_pct_and_validate_record(self):
        self.assertAlmostEqual(normalize_pct(0.4521), 45.21)
        self.assertAlmostEqual(normalize_pct(45.21), 45.21)
        with self.assertRaises(ValueError):
            normalize_pct(0.0)
        with self.assertRaises(ValueError):
            normalize_pct(105.0)

        today = date(2026, 12, 27)
        ok = validate_record("2026-12-25", 3557.74, 5120.85, 12349.95, 41.46, today=today)
        self.assertAlmostEqual(ok["pct"], 41.46)
        # 未来日期拒绝
        with self.assertRaises(ValueError):
            validate_record("2026-12-28", 3557.74, 5120.85, 12349.95, 41.46, today=today)
        # 前5%成交额大于总成交额拒绝
        with self.assertRaises(ValueError):
            validate_record("2026-12-25", 3557.74, 15000.0, 12000.0, 41.46, today=today)
        # 成交额比值与拥挤度偏差超阈值拒绝（防止列错位）
        with self.assertRaises(ValueError):
            validate_record("2026-12-25", 3557.74, 5120.85, 12349.95, 55.00, today=today)

    def test_parse_api_items_preserves_hidden_calendar_skeleton(self):
        today = date(2026, 12, 27)
        items = [
            {"date": "2026-10-16", "close": 3716.28, "congestion": 0.4166,
             "top5Amount": 653607549.8, "totalAmount": 1569066001.5},
            {"date": "2026-10-19"},  # 非 VIP 隐藏尾部骨架
            {"date": "2026-10-20"},
        ]
        valid, cal = parse_api_items(items, today=today)
        self.assertEqual(cal, {"2026-10-16", "2026-10-19", "2026-10-20"})
        self.assertEqual(list(valid.keys()), ["2026-10-16"])
        self.assertAlmostEqual(valid["2026-10-16"]["top5_yi"], 6536.0755, places=3)
        self.assertAlmostEqual(valid["2026-10-16"]["pct"], 41.66, places=2)

        # 冲突同日记录拒绝
        conflict = [
            {"date": "2026-10-16", "close": 3716.28, "congestion": 0.4166},
            {"date": "2026-10-16", "close": 3716.28, "congestion": 0.4800},
        ]
        with self.assertRaises(ValueError):
            parse_api_items(conflict, today=today)

    def test_parse_html_table_dynamic_headers_and_cross_check(self):
        today = date(2026, 12, 27)
        # 故意打乱列顺序以测试动态表头定位抗改版能力
        html = """
        <table>
          <tr><th>拥挤度(%)</th><th>日期</th><th>总成交额(亿元)</th><th>收盘价</th><th>前5%个股成交额(亿元)</th></tr>
          <tr><td>41.46</td><td>2026-12-25</td><td>12349.95</td><td>3557.74</td><td>5120.85</td></tr>
          <tr><td>99.00</td><td>2026-12-24</td><td>12058.11</td><td>3583.72</td><td>5191.60</td></tr>
        </table>
        """
        parsed = parse_html_table(html, today=today)
        # 第一行交叉校验通过，第二行(5191.6/12058.11=43.05% vs 99%)被自动丢弃
        self.assertEqual(list(parsed.keys()), ["2026-12-25"])
        self.assertAlmostEqual(parsed["2026-12-25"]["close"], 3557.74)
        self.assertAlmostEqual(parsed["2026-12-25"]["pct"], 41.46)

    def test_merge_market_series_only_grow_and_auto_backfill(self):
        # Day 1：API 有 10-16，隐藏 10-19；网页表格有 11-16
        r_old = {"close": 3716.28, "top5_yi": 6536.08, "total_yi": 15690.66, "pct": 41.66}
        r_recent = {"close": 3602.57, "top5_yi": 6566.0, "total_yi": 14941.57, "pct": 43.94}
        m1, st1 = merge_market_series(
            existing={},
            api_valid={"2026-10-16": r_old},
            html_recent={"2026-11-16": r_recent},
            calendar_dates={"2026-10-16", "2026-10-19", "2026-11-16"},
        )
        self.assertIsNone(m1["2026-10-19"])
        self.assertEqual(st1["remaining_gaps"], 1)

        # Day 2：API 窗口前进解锁 10-19，同时网页表格滚动掉旧行 -> 自动回填缺口且历史不丢
        r_gap = {"close": 3700.0, "top5_yi": 6000.0, "total_yi": 14000.0, "pct": 42.86}
        r_new = {"close": 3610.0, "top5_yi": 6100.0, "total_yi": 14500.0, "pct": 42.07}
        m2, st2 = merge_market_series(
            existing=m1,
            api_valid={"2026-10-16": r_old, "2026-10-19": r_gap},
            html_recent={"2026-11-17": r_new},
            calendar_dates={"2026-10-16", "2026-10-19", "2026-11-16", "2026-11-17"},
        )
        self.assertEqual(st2["backfilled_gaps"], 1)
        self.assertEqual(st2["remaining_gaps"], 0)
        self.assertIn("2026-11-16", m2)  # 只进不出
        self.assertAlmostEqual(m2["2026-10-19"]["pct"], 42.86)

    def test_rate_limit_no_retry_and_index_circuit_breaker(self):
        calls = {"n": 0}

        class FakeSession:
            def get(self, url, **kwargs):
                calls["n"] += 1
                resp = mock.Mock()
                resp.status_code = 501
                return resp

        with self.assertRaises(RateLimitError):
            _request_with_retry(FakeSession(), "https://example.test/api", max_attempts=3)
        self.assertEqual(calls["n"], 1)  # 501 立即停止，不重试

        # 验证熔断器：长窗口先试腾讯 -> 触发 RateLimitError -> 熔断腾讯并切换新浪 -> 下次不再打腾讯
        disabled: set[str] = set()
        t_calls = {"n": 0}

        def fake_tencent(*a, **kw):
            t_calls["n"] += 1
            raise RateLimitError("501 blocked")

        with mock.patch("congestion.fetch.fetch_index_tencent", side_effect=fake_tencent), \
             mock.patch("congestion.fetch.fetch_index_sina", return_value={"2026-12-25": 3557.74}):
            rows1, src1 = fetch_index_closes(
                "000001.SH", date(2025, 1, 1), date(2026, 12, 25), disabled_providers=disabled
            )
            rows2, src2 = fetch_index_closes(
                "399001.SZ", date(2025, 1, 1), date(2026, 12, 25), disabled_providers=disabled
            )
        self.assertEqual(src1, "sina")
        self.assertEqual(src2, "sina")
        self.assertIn("tencent", disabled)
        self.assertEqual(t_calls["n"], 1)  # 第二只指数直接跳过已熔断的腾讯
        self.assertEqual(rows1["2026-12-25"], 3557.74)
        self.assertEqual(rows2["2026-12-25"], 3557.74)

    def test_run_all_sources_fail_preserves_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            snap = Path(tmp) / "snapshot.csv"
            idx_snap = Path(tmp) / "index_snapshot.csv"
            snap.write_text(",".join(SNAPSHOT_COLS) + "\n", encoding="utf-8")
            before_bytes = snap.read_bytes()

            bad_client = mock.Mock()
            bad_client.fetch_market.side_effect = RuntimeError("upstream down")

            with mock.patch("congestion.fetch.time.sleep"), \
                 mock.patch.dict("os.environ", {"GITHUB_ACTIONS": ""}):
                rc_local = run(snap, idx_snap, interval=0, legu_client=bad_client)
            self.assertEqual(rc_local, 0)
            self.assertEqual(snap.read_bytes(), before_bytes)

            with mock.patch("congestion.fetch.time.sleep"), \
                 mock.patch.dict("os.environ", {"GITHUB_ACTIONS": "true"}):
                rc_ci = run(snap, idx_snap, interval=0, legu_client=bad_client)
            self.assertEqual(rc_ci, 1)
            self.assertEqual(snap.read_bytes(), before_bytes)

    def test_import_local_csv_backfills_gap(self):
        with tempfile.TemporaryDirectory() as tmp:
            snap = Path(tmp) / "snapshot.csv"
            legacy = Path(tmp) / "congestion_cache.csv"
            write_snapshot(snap, {
                "ashares": {"2026-10-19": None},
                "szshares": {},
                "cyshares": {},
            })
            legacy.write_text(
                "date,close,congestion\n2026-10-19,3705.12,42.35\n",
                encoding="utf-8-sig",
            )
            stats = import_local_csv(snap, legacy, "ashares", today=date(2026, 12, 27))
            self.assertEqual(stats["backfilled_gaps"], 1)
            loaded = read_snapshot(snap)
            self.assertAlmostEqual(loaded["ashares"]["2026-10-19"]["pct"], 42.35)

    def test_html_fallback_preserves_4dec_api_precision(self):
        existing = {
            "2026-12-30": {"close": 3583.5712, "top5_yi": 5347.7912, "total_yi": 12576.3345, "pct": 42.5227}
        }
        html_recent = {
            "2026-12-30": {"close": 3583.57, "top5_yi": 5347.79, "total_yi": 12576.33, "pct": 42.52},
            "2026-12-31": {"close": 3610.97, "top5_yi": 5766.98, "total_yi": 13183.94, "pct": 43.74},
        }
        merged, _ = merge_market_series(
            existing=existing,
            api_valid={},
            html_recent=html_recent,
            calendar_dates={"2026-12-30", "2026-12-31"},
        )
        # 已有 4 位小数记录不得被 2 位小数网页表降级覆盖，新日期正常补入
        self.assertAlmostEqual(merged["2026-12-30"]["pct"], 42.5227, places=4)
        self.assertAlmostEqual(merged["2026-12-30"]["close"], 3583.5712, places=4)
        self.assertAlmostEqual(merged["2026-12-31"]["pct"], 43.74, places=4)

    def test_all_malformed_api_rejected_and_negative_turnover_not_bypassed(self):
        from congestion.fetch import LeguClient
        today = date(2026, 12, 31)
        # 负成交额不得被静默剥离绕过校验
        valid, _ = parse_api_items(
            [{"date": "2026-12-31", "close": 3350.0, "congestion": 45.0,
              "top5AmountYi": -100.0, "totalAmountYi": 10000.0}],
            today=today,
        )
        self.assertEqual(valid, {})

        # API 返回非空 items 但全部异常（valid={}）且无网页数据时必须报错，不写空骨架
        fake_page = mock.Mock(status_code=200, text="<html></html>")
        fake_api = mock.Mock(status_code=200)
        fake_api.json.return_value = {"items": [{"date": "2026-12-31", "close": -10.0, "congestion": 45.0}]}
        sess = mock.Mock()
        sess.headers = {}
        sess.get.side_effect = [fake_page, fake_api, fake_api, fake_api]
        client = LeguClient(session=sess)
        with self.assertRaises(RuntimeError):
            client.fetch_market("ashares-congestion", today=today)

    def test_index_tencent_server_cap_pagination_and_eastmoney_unadjusted(self):
        from congestion.fetch import fetch_index_eastmoney, fetch_index_sina, fetch_index_tencent

        # 模拟腾讯服务端上限 640（< 800）仍应继续向前回溯
        days = []
        d = date(2022, 1, 4)
        while len(days) < 900:
            if d.weekday() < 5:
                days.append(d.isoformat())
            d += timedelta(days=1)

        def fake_get(url, **kwargs):
            p = url.split("param=")[1]
            parts = p.split("%2C") if "%2C" in p else p.split(",")
            s_d, e_d = parts[2], parts[3]
            sub = [x for x in days if s_d <= x <= e_d][-640:]
            resp = mock.Mock(status_code=200)
            resp.json.return_value = {"data": {"sh000001": {"day": [[x, "3000", "3100", "3120", "2990"] for x in sub]}}}
            return resp

        sess = mock.Mock()
        sess.get.side_effect = fake_get
        with mock.patch("congestion.fetch.time.sleep"):
            rows = fetch_index_tencent("sh000001", date.fromisoformat(days[0]), date.fromisoformat(days[-1]), session=sess)
        self.assertEqual(len(rows), 900)

        # 新浪历史区间 datalen 应按距今日跨度计算，而非 end - start
        sina_urls = []
        def fake_sina(url, **kwargs):
            sina_urls.append(url)
            resp = mock.Mock(status_code=200, text='var _k=[{"day":"2015-06-12","close":"5166.35"}]')
            return resp

        sess2 = mock.Mock()
        sess2.get.side_effect = fake_sina
        s_rows = fetch_index_sina("sh000001", date(2015, 1, 1), date(2016, 12, 31), session=sess2)
        self.assertIn("2015-06-12", s_rows)
        datalen = int(sina_urls[0].split("datalen=")[1])
        self.assertGreaterEqual(datalen, 2000)

        # 东财指数必须请求不复权 fqt="0"
        em_params = []
        def fake_em(url, params=None, **kwargs):
            em_params.append(dict(params or {}))
            resp = mock.Mock(status_code=200)
            resp.json.return_value = {"data": {"klines": ["2026-12-31,3600,3610.97,3620,3590,100"]}}
            return resp

        sess3 = mock.Mock()
        sess3.get.side_effect = fake_em
        fetch_index_eastmoney("1.000001", date(2026, 12, 1), date(2026, 12, 31), session=sess3)
        self.assertEqual(em_params[0]["fqt"], "0")



class BuildAndRepoTests(unittest.TestCase):
    def test_gap_aware_ma_never_bridges_gaps(self):
        # 索引 3 为缺口 None；窗口=3 时，只有索引 2 和索引 6 拥有连续 3 日有效值
        vals = [30.0, 40.0, 50.0, None, 36.0, 42.0, 48.0]
        ma3 = gap_aware_ma(vals, 3)
        self.assertEqual(ma3[0], None)
        self.assertEqual(ma3[1], None)
        self.assertAlmostEqual(ma3[2], 40.0)
        self.assertIsNone(ma3[3])
        self.assertIsNone(ma3[4])  # 缺口后第 1 日绝不跨缺口
        self.assertIsNone(ma3[5])  # 缺口后第 2 日绝不跨缺口
        self.assertAlmostEqual(ma3[6], 42.0)

    def test_find_gap_ranges_quantile_and_status(self):
        dates = [f"2026-01-0{i}" for i in range(1, 8)]
        vals = [None, 35.0, None, None, 40.0, 42.0, None]
        # 首尾有效之外的 None 不计入中间缺口，只统计 [1..5] 内的 [2..3]
        gaps = find_gap_ranges(dates, vals)
        self.assertEqual(gaps, [{"start": "2026-01-03", "end": "2026-01-04", "count": 2}])
        self.assertAlmostEqual(quantile_linear([10.0, 20.0, 30.0, 40.0], 0.1), 13.0)
        self.assertEqual(classify_status(39.9)[0], "normal")
        self.assertEqual(classify_status(45.0)[0], "elevated")
        self.assertEqual(classify_status(50.0)[0], "warning")

    def _write_synth_snapshots(self, snap: Path, idx_snap: Path, n: int = 30, mutate=None):
        d = date(2026, 1, 2)
        rows = []
        idx_rows = []
        for i in range(n):
            while d.weekday() >= 5:
                d += timedelta(days=1)
            row = {"date": d.isoformat()}
            for m in MARKET_KEYS:
                row[f"{m}_close"] = f"{3000 + i:.4f}"
                row[f"{m}_top5_yi"] = "4000.0000"
                row[f"{m}_total_yi"] = "10000.0000"
                row[f"{m}_pct"] = "40.0000"
            if mutate:
                mutate(i, row)
            rows.append(row)
            idx_rows.append({"date": d.isoformat(), **{c: f"{3000 + i:.4f}" for c in INDEX_CODES}})
            d += timedelta(days=1)
        with snap.open("w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=SNAPSHOT_COLS, lineterminator="\n")
            w.writeheader()
            w.writerows(rows)
        with idx_snap.open("w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=INDEX_COLS, lineterminator="\n")
            w.writeheader()
            w.writerows(idx_rows)

    def test_build_rejects_bad_snapshot_data(self):
        cases = {
            "dup_date": lambda i, r: r.update(date="2026-01-02") if i == 1 else None,
            "future_date": lambda i, r: r.update(date="2027-01-05") if i == 29 else None,
            "pct_over_100": lambda i, r: r.update(ashares_pct="105.0") if i == 0 else None,
            "bad_close": lambda i, r: r.update(szshares_close="-10") if i == 0 else None,
            "ratio_mismatch": lambda i, r: r.update(cyshares_pct="55.0") if i == 0 else None,
        }
        for name, mutate in cases.items():
            with tempfile.TemporaryDirectory() as tmp, self.subTest(case=name):
                snap = Path(tmp) / "snap.csv"
                idx = Path(tmp) / "idx.csv"
                self._write_synth_snapshots(snap, idx, n=30, mutate=mutate)
                with self.assertRaises(ValueError):
                    load_payload(snap, idx, min_valid_rows=20, today=date(2026, 12, 27))

        # 有效样本不足门禁
        with tempfile.TemporaryDirectory() as tmp:
            snap = Path(tmp) / "snap.csv"
            idx = Path(tmp) / "idx.csv"
            self._write_synth_snapshots(snap, idx, n=10)
            with self.assertRaises(ValueError):
                load_payload(snap, idx, min_valid_rows=20, today=date(2026, 12, 27))

    def test_repo_snapshots_and_html_build(self):
        self.assertTrue(REPO_SNAPSHOT.is_file(), "仓库缺少 congestion/snapshot.csv")
        self.assertTrue(REPO_INDEX_SNAPSHOT.is_file(), "仓库缺少 congestion/index_snapshot.csv")
        with tempfile.TemporaryDirectory() as tmp:
            out_html = Path(tmp) / "congestion.html"
            payload = build(REPO_SNAPSHOT, REPO_INDEX_SNAPSHOT, out_html)
            html = out_html.read_text(encoding="utf-8")
            self.assertNotIn(MARKER, html)
            self.assertIn('href="index.html"', html)
            self.assertGreater(out_html.stat().st_size, 200_000)

            start = html.index("const D = ") + len("const D = ")
            end = html.index(";\n", start)
            parsed = json.loads(html[start:end])
            self.assertEqual(parsed["schema"], 1)
            self.assertEqual(parsed["calendar_count"], len(parsed["dates"]))
            for mkey in MARKET_KEYS:
                m = parsed["markets"][mkey]
                s = m["stats"]
                self.assertGreaterEqual(s["valid_count"], 3500)
                self.assertEqual(len(m["pct"]), parsed["calendar_count"])
                self.assertTrue(0 < s["p10"] < s["p50"] < s["p90"] < 100)
                self.assertIsNotNone(s["latest_ma5"])
            for code in INDEX_CODES:
                idx = parsed["indexes"][code]
                self.assertEqual(len(idx["closes"]), parsed["calendar_count"])
                self.assertGreater(idx["valid_count"], 1500)
                self.assertIsNotNone(idx["latest_close"])

    def test_make_chart_resolve_index(self):
        self.assertEqual(resolve_index_code(None, "cyshares"), "399006.SZ")
        self.assertEqual(resolve_index_code("深证成指", "ashares"), "399001.SZ")
        self.assertEqual(resolve_index_code("000300.sh", "ashares"), "000300.SH")
        with self.assertRaises(ValueError):
            resolve_index_code("不存在的指数", "ashares")

    def test_latest_ma5_rank_pct_never_zero_on_rounding(self):
        with tempfile.TemporaryDirectory() as tmp:
            snap = Path(tmp) / "snap.csv"
            idx = Path(tmp) / "idx.csv"

            def mutate(i, r):
                # 前 25 天 40%，最后 5 天平均恰好为 20.00004（四舍五入后 20.0 < 20.00004）
                if i >= 25:
                    pct = 20.0002 if i == 29 else 20.0
                    top5 = pct * 100.0
                    for m in MARKET_KEYS:
                        r[f"{m}_pct"] = f"{pct:.4f}"
                        r[f"{m}_top5_yi"] = f"{top5:.4f}"
                        r[f"{m}_total_yi"] = "10000.0000"

            self._write_synth_snapshots(snap, idx, n=30, mutate=mutate)
            payload = load_payload(snap, idx, min_valid_rows=20, today=date(2026, 12, 27))
            rank_pct = payload["markets"]["ashares"]["stats"]["latest_ma5_rank_pct"]
            self.assertGreater(rank_pct, 0.0)



if __name__ == "__main__":
    unittest.main()
