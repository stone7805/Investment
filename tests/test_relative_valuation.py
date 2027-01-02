# -*- coding: utf-8 -*-
"""无网络测试：相对估值口径、数据边界、低频与页面安全。"""
import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import pandas as pd

from relative_valuation.core import (BENCHMARK_CODE, EXPECTED_CODES, build_snapshot,
                                     check_snapshot, load_config, normalize_index, relative_pair,
                                     with_erp, normalize_treasury)
from relative_valuation.fetch import RequestLimited, RequestPacer, fetch_index, fetch_treasury, fetch_and_save
from relative_valuation.build import build, MARKER

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "relative_valuation/indexes.json"


def treasury_sample(days):
    return pd.DataFrame({"date": pd.to_datetime(days).strftime("%Y-%m-%d"),
                         "cn_10y": [2.0] * len(days)})


def sample(code, end=date(2026, 11, 27)):
    days = pd.bdate_range(end - timedelta(days=133), end)
    pe = 12 if code == BENCHMARK_CODE else 24
    return pd.DataFrame({"date": days.strftime("%Y-%m-%d"), "close": [1000.] * len(days),
                         "pe": [pe] * len(days), "pb": [1.5 if code == BENCHMARK_CODE else 3.] * len(days),
                         "roe": [.1] * len(days)})


class RelativeValuationTests(unittest.TestCase):
    def test_config_eight_and_benchmark(self):
        c = load_config(CONFIG)
        self.assertEqual([t["code"] for t in c["targets"]], list(EXPECTED_CODES))
        self.assertEqual(c["benchmark"]["code"], BENCHMARK_CODE)

    def test_same_day_ratio_and_percentile(self):
        end = date(2026, 11, 27)
        start = date(2026, 7, 1)
        bench, _ = normalize_index(sample(BENCHMARK_CODE), BENCHMARK_CODE, start, end)
        target = sample(EXPECTED_CODES[0])
        target.loc[0, "pe"] = -99999
        target.loc[1, "pb"] = None
        target = target.loc[target.date != target.date.iloc[6]]
        main, meta = normalize_index(target, EXPECTED_CODES[0], start, end)
        res = relative_pair(main, bench)
        self.assertEqual(meta["missing_pe"], 1)
        self.assertEqual(meta["missing_pb"], 1)
        self.assertEqual(res["rows"][0]["pe"], None)
        self.assertEqual(res["rows"][1]["pb"], None)
        self.assertEqual(res["stats"]["pe"]["latest"], 2)
        self.assertEqual(res["stats"]["pe"]["percentile"], 100)
        self.assertEqual(res["stats"]["pe"]["count"], len(res["rows"]) - 1)

    def test_own_percentile_uses_raw_days_not_benchmark_intersection(self):
        from relative_valuation.core import absolute_series
        start, end = date(2026, 7, 1), date(2026, 11, 27)
        target = sample(EXPECTED_CODES[0])
        target.loc[0, "pe"] = -99999
        target.loc[1, "pb"] = None
        target.loc[len(target) - 1, "pe"] = 48
        main, meta = normalize_index(target, EXPECTED_CODES[0], start, end)
        bench = sample(BENCHMARK_CODE).iloc[:-1]
        bench, _ = normalize_index(bench, BENCHMARK_CODE, start, end)
        own = absolute_series(main)
        relative = relative_pair(main, bench)
        self.assertEqual(meta["missing_pe"], 1)
        self.assertEqual(own["stats"]["pe"]["latest"], 48)
        self.assertEqual(own["stats"]["pe"]["percentile"], 100)
        self.assertEqual(own["stats"]["pe"]["date"], "2026-11-27")
        self.assertEqual(own["stats"]["pe"]["count"], len(main) - 1)
        self.assertEqual(own["stats"]["pb"]["count"], len(main) - 1)
        self.assertEqual(relative["stats"]["pe"]["date"], str(bench.index[-1].date()))
        self.assertNotEqual(own["stats"]["pe"]["count"], relative["stats"]["pe"]["count"])

    def test_fail_on_repeated_dates_and_invalid_close(self):
        end = date(2026, 11, 27)
        s = sample(EXPECTED_CODES[0])
        with self.assertRaisesRegex(ValueError, "重复"):
            normalize_index(pd.concat([s, s.iloc[[1]]]), EXPECTED_CODES[0], date(2026, 6, 1), end)
        s.loc[0, "close"] = 0
        with self.assertRaisesRegex(ValueError, "收盘"):
            normalize_index(s, EXPECTED_CODES[0], date(2026, 6, 1), end)

    def test_snapshot_validation_and_failed_build_keeps_old(self):
        c = load_config(CONFIG)
        frames = {code: sample(code) for code in (BENCHMARK_CODE, *EXPECTED_CODES)}
        base = build_snapshot(frames, c, date(2026, 11, 28))
        payload = with_erp(base, treasury_sample(pd.bdate_range("2026-07-17", "2026-11-27")), source="测试国债收益率")
        check_snapshot(payload)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            inp = root / "snap.json"
            out = root / "relative.html"
            inp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            build(inp, out)
            html = out.read_text(encoding="utf-8")
            self.assertIn('const D={', html)
            self.assertNotIn(MARKER, html)
            self.assertEqual(html.count('"stats"'), 16)
            for label in ('PE 自身分位', 'PB 自身分位', '相对沪深300 PE 分位', '相对沪深300 PB 分位', 'ERP 五年分位'):
                self.assertIn(label, html)
            self.assertIn('metricCell(item.erp', html)
            data = json.loads(inp.read_text(encoding="utf-8"))
            data["indexes"][EXPECTED_CODES[0]]["stats"]["pe"]["latest"] = 9
            inp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            before = out.read_bytes()
            with self.assertRaisesRegex(ValueError, "不一致"):
                build(inp, out)
            self.assertEqual(out.read_bytes(), before)
            data = json.loads(json.dumps(payload))
            data["indexes"][EXPECTED_CODES[0]]["absolute"]["stats"]["pb"]["percentile"] = 99
            inp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "自身PB.*不一致"):
                build(inp, out)
            self.assertEqual(out.read_bytes(), before)
            data = json.loads(json.dumps(payload))
            data["indexes"][EXPECTED_CODES[0]]["absolute"]["rows"][-1]["pe"] = 1.0
            inp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "自身PE.*不一致"):
                build(inp, out)
            self.assertEqual(out.read_bytes(), before)
            data = json.loads(json.dumps(payload))
            data["indexes"][EXPECTED_CODES[0]]["erp"]["percentile"] = -1
            inp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "ERP percentile.*不一致"):
                build(inp, out)
            self.assertEqual(out.read_bytes(), before)

    def test_stale_data_stops_release(self):
        frames = {code: sample(code, date(2026, 10, 1)) for code in (BENCHMARK_CODE, *EXPECTED_CODES)}
        with self.assertRaisesRegex(ValueError, "滞后"):
            build_snapshot(frames, load_config(CONFIG), date(2026, 11, 28))

    def test_percentile_tie_rule(self):
        s = pd.DataFrame({"pe": [1., 2., 2.], "pb": [1., 3., 3.]},
                         index=pd.to_datetime(["2026-10-01", "2026-10-02", "2026-10-05"]))
        b = pd.DataFrame({"pe": [1., 1., 1.], "pb": [1., 1., 1.]}, index=s.index)
        # 只测试内部分位函数，确保沿用原脚本 <= 最新值 / 样本量的口径。
        from relative_valuation.core import _summary
        rows = [{"date": str(d.date()), "pe": float(s.loc[d, "pe"]), "pb": float(s.loc[d, "pb"])} for d in s.index]
        with patch("relative_valuation.core.MIN_OBSERVATIONS", 3):
            self.assertEqual(_summary(rows, "pe")["percentile"], 100.)
            self.assertEqual(_summary(rows, "pe")["p50"], 2.)

    def test_erp_same_day_percentile_and_missing(self):
        frames = {code: sample(code) for code in (BENCHMARK_CODE, *EXPECTED_CODES)}
        base = build_snapshot(frames, load_config(CONFIG), date(2026, 11, 28))
        days = pd.bdate_range("2026-07-17", "2026-11-27")
        treasury = treasury_sample(days)
        treasury.loc[treasury.index[-1], "cn_10y"] = 1.5
        treasury = treasury[treasury.date != "2026-08-03"]
        result = with_erp(base, treasury, source="测试国债收益率")
        item = result["indexes"][EXPECTED_CODES[0]]["erp"]
        self.assertEqual(result["schema"], 3)
        self.assertEqual(item["date"], "2026-11-27")
        self.assertEqual(item["count"], len(days) - 1)
        self.assertAlmostEqual(item["latest"], 100 / 24 - 1.5)
        self.assertAlmostEqual(item["percentile"], 100.0)
        self.assertEqual(item["cn_10y"], 1.5)
        self.assertEqual(result["treasury"]["fetch_audit"], {"raw_rows": len(days) - 1, "null_yield_rows": 0})
        check_snapshot(result)

    def test_treasury_validation_and_stale_rejected(self):
        days = pd.bdate_range("2026-08-01", "2026-11-27")
        raw = treasury_sample(days)
        duplicate = pd.concat([raw, raw.iloc[[1]]], ignore_index=True)
        with self.assertRaisesRegex(ValueError, "重复"):
            normalize_treasury(duplicate, date(2026, 8, 1), date(2026, 11, 28))
        bad = raw.copy()
        bad.loc[0, "cn_10y"] = -1
        with self.assertRaisesRegex(ValueError, "0%—100%"):
            normalize_treasury(bad, date(2026, 8, 1), date(2026, 11, 28))
        with self.assertRaisesRegex(ValueError, "超过14天"):
            normalize_treasury(raw, date(2026, 8, 1), date(2026, 12, 20))

    def test_treasury_null_holidays_are_audited_not_imputed(self):
        days = pd.bdate_range("2026-07-17", "2026-11-27")
        raw = treasury_sample(days)
        raw.loc[3, "cn_10y"] = None
        raw.loc[8, "cn_10y"] = None
        valid, meta = normalize_treasury(raw, date(2026, 7, 1), date(2026, 11, 28))
        self.assertEqual(meta["source_rows"], len(raw))
        self.assertEqual(meta["missing_yield"], 2)
        self.assertEqual(meta["count"], len(raw) - 2)
        self.assertNotIn(pd.Timestamp(raw.loc[3, "date"]), valid.index)
        frames = {code: sample(code) for code in (BENCHMARK_CODE, *EXPECTED_CODES)}
        base = build_snapshot(frames, load_config(CONFIG), date(2026, 11, 28))
        payload = with_erp(base, raw, source="测试含休市空值国债数据")
        self.assertEqual(payload["treasury"]["fetch_audit"]["null_yield_rows"], 2)
        self.assertEqual(payload["indexes"][EXPECTED_CODES[0]]["erp"]["count"], len(raw) - 2)
        check_snapshot(payload)
        bad = json.loads(json.dumps(payload))
        bad["treasury"]["fetch_audit"]["null_yield_rows"] += 1
        with self.assertRaisesRegex(ValueError, "空值审计不一致"):
            check_snapshot(bad)

    def test_treasury_fetch_paging_and_limit(self):
        import io
        from email.message import Message
        class Response:
            def __init__(self, payload):
                self.body = io.BytesIO(json.dumps(payload).encode("utf-8"))
                self.headers = Message()
                self.headers["Content-Type"] = "text/plain;charset=UTF-8"
            def __enter__(self): return self
            def __exit__(self, *args): self.body.close()
            def read(self, n): return self.body.read(n)
        pages = [Response({"success": True, "result": {"pages": 2, "data": [{"SOLAR_DATE": "2026-11-25", "EMM00166466": 1.59}]}}),
                 Response({"success": True, "result": {"pages": 2, "data": [{"SOLAR_DATE": "2026-11-26", "EMM00166466": None}]}})]
        pacer = RequestPacer(12, clock=iter([0, 2, 12]).__next__, sleep=lambda _: None, jitter=lambda *_: 0)
        with patch("relative_valuation.fetch.urllib.request.urlopen", side_effect=pages) as fake:
            frame = fetch_treasury(date(2026, 11, 20), date(2026, 11, 28), pacer)
        self.assertEqual(fake.call_count, 2)
        self.assertEqual(len(frame), 2)
        self.assertTrue(pd.isna(frame.iloc[-1]["cn_10y"]))
        with patch("relative_valuation.fetch.urllib.request.urlopen", side_effect=HTTPError("url", 429, "limited", {}, None)) as fake:
            with self.assertRaises(RequestLimited):
                fetch_treasury(date(2026, 11, 20), date(2026, 11, 28), RequestPacer(12))
            self.assertEqual(fake.call_count, 1)

    def test_fetch_failure_preserves_existing_cache(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "relative.json"
            out.write_text('previous', encoding="utf-8")
            def fake_index(code, start, end, pacer): return sample(code)
            def fake_yield(start, end, pacer):
                raise RequestLimited("国债收益率受限")
            with self.assertRaises(RequestLimited):
                fetch_and_save(CONFIG, out, end=date(2026, 11, 28), fetcher=fake_index,
                               yield_fetcher=fake_yield, pacer=RequestPacer(12))
            self.assertEqual(out.read_text(encoding="utf-8"), 'previous')

    def test_limiter_halts_without_retry(self):
        pacer = RequestPacer(8, clock=lambda: 0, sleep=lambda _: None, jitter=lambda *_: 0)
        with patch("relative_valuation.fetch.urllib.request.urlopen", side_effect=HTTPError("url", 429, "limited", {}, None)) as mock:
            with self.assertRaises(RequestLimited):
                fetch_index("399001.SZ", date(2021, 11, 28), date(2026, 11, 28), pacer)
            self.assertEqual(mock.call_count, 1)

    def test_pacer_minimum(self):
        with self.assertRaises(ValueError):
            RequestPacer(7)
        calls = []
        pacer = RequestPacer(12, clock=iter([0, 2, 12]).__next__, sleep=calls.append, jitter=lambda *_: 0)
        pacer.wait()
        pacer.wait()
        self.assertEqual(calls, [10])

    def test_treasury_rejects_empty_page_and_count_mismatch(self):
        import io
        from email.message import Message

        class Response:
            def __init__(self, payload):
                self.body = io.BytesIO(json.dumps(payload).encode("utf-8"))
                self.headers = Message()
                self.headers["Content-Type"] = "application/json"
            def __enter__(self): return self
            def __exit__(self, *args): self.body.close()
            def read(self, n): return self.body.read(n)

        # 空页拦截（page 2 为 []）
        empty_mid = [
            Response({"success": True, "result": {"pages": 2, "count": 2, "data": [{"SOLAR_DATE": "2026-11-25", "EMM00166466": 1.59}]}}),
            Response({"success": True, "result": {"pages": 2, "count": 2, "data": []}}),
        ]
        pacer = RequestPacer(8, clock=lambda: 0, sleep=lambda _: None, jitter=lambda *_: 0)
        with patch("relative_valuation.fetch.urllib.request.urlopen", side_effect=empty_mid):
            with self.assertRaisesRegex(ValueError, "空数据|缺失|条数"):
                fetch_treasury(date(2026, 11, 20), date(2026, 11, 28), pacer)

        # count 与实际返回条数不一致拦截
        short_count = [
            Response({"success": True, "result": {"pages": 1, "count": 500, "data": [{"SOLAR_DATE": "2026-11-25", "EMM00166466": 1.59}]}}),
        ]
        with patch("relative_valuation.fetch.urllib.request.urlopen", side_effect=short_count):
            with self.assertRaisesRegex(ValueError, "条数|不符"):
                fetch_treasury(date(2026, 11, 20), date(2026, 11, 28), pacer)

    def test_uses_beijing_today_not_utc_date_today(self):
        # 模拟 UTC=2026-12-30 18:00 (北京时间周四 2026-12-31 02:00)
        from datetime import datetime
        from zoneinfo import ZoneInfo

        bj_dt = datetime(2026, 12, 31, 2, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
        fake_utc_today = date(2026, 12, 30)

        class FakeDate(date):
            @classmethod
            def today(cls):
                return fake_utc_today

        s = sample(BENCHMARK_CODE, end=date(2026, 12, 31))
        t = treasury_sample(pd.bdate_range("2026-08-01", "2026-12-31"))
        with patch("relative_valuation.core.date", FakeDate), \
             patch("relative_valuation.core._bj_now", return_value=bj_dt):
            clean, meta = normalize_index(s, BENCHMARK_CODE, date(2026, 7, 1), date(2026, 12, 31))
            self.assertEqual(meta["last_raw"], "2026-12-31")
            y, ymeta = normalize_treasury(t, date(2026, 7, 1), date(2026, 12, 31))
            self.assertEqual(ymeta["last"], "2026-12-31")


if __name__ == "__main__":
    unittest.main()
