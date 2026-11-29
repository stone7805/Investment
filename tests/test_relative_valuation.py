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
                                     check_snapshot, load_config, normalize_index, relative_pair)
from relative_valuation.fetch import RequestLimited, RequestPacer, fetch_index
from relative_valuation.build import build, MARKER

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "relative_valuation/indexes.json"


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
        payload = build_snapshot(frames, c, date(2026, 11, 28))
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
            self.assertIn('PE 自身五年历史分位', html)
            self.assertIn('PB 自身五年历史分位', html)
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


if __name__ == "__main__":
    unittest.main()
