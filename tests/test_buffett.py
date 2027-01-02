# -*- coding: utf-8 -*-
import json
import math
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

from buffett.fetch import fetch_and_save, normalize
from buffett.build import build, check_payload
from build_portal import build as build_portal

ROOT = Path(__file__).resolve().parents[1]


def sample(count=46):
    days = pd.bdate_range("2026-10-19", periods=count)
    return pd.DataFrame({"日期": days, "总市值": [10000.0 + i * 10 for i in range(count)],
                         "GDP": [20000.0 for _ in range(count)], "收盘价": [3000.0] * count})


class BuffettTests(unittest.TestCase):
    def test_pctile_and_missing_window(self):
        raw = sample()
        raw.iloc[4, raw.columns.get_loc("总市值")] = 10000.0
        subset, stats = normalize(raw, today=date(2026, 12, 25))
        self.assertTrue(pd.isna(subset.iloc[0]["pctile_10y"]))
        self.assertTrue(pd.isna(subset.iloc[28]["pctile_10y"]))
        self.assertTrue(0 <= stats["latest_pct"] <= 100)
        self.assertAlmostEqual(stats["latest"], stats["latest_tmc"] / stats["latest_gdp"] * 100)
        self.assertEqual(stats["sample_count"], len(subset))

    def test_identical_duplicate_allowed_conflict_rejected(self):
        raw = sample()
        same = pd.concat([raw, raw.iloc[[1]]], ignore_index=True)
        sub, _ = normalize(same, today=date(2026, 12, 25))
        self.assertEqual(len(sub), len(raw))
        broken = raw.iloc[[1]].copy()
        broken["总市值"] += 20
        with self.assertRaisesRegex(ValueError, "冲突"):
            normalize(pd.concat([raw, broken]), today=date(2026, 12, 25))

    def test_invalid_and_future_rejected(self):
        for field, value in [("GDP", 0), ("总市值", float("inf")), ("总市值", None)]:
            with self.subTest(field=field, value=value):
                raw = sample()
                raw.loc[0, field] = value
                with self.assertRaises(ValueError):
                    normalize(raw, today=date(2026, 12, 25))
        with self.assertRaisesRegex(ValueError, "未来"):
            normalize(sample(), today=date(2026, 10, 19))
        with self.assertRaisesRegex(ValueError, "超过 14 天"):
            normalize(sample(), today=date(2027, 1, 31))

    def test_single_fetch_and_site_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            calls = []
            def fake_fetch():
                calls.append(1)
                return sample()
            source = root / "buffett.json"
            csv = root / "buffett.csv"
            payload = fetch_and_save(source, csv, fetcher=fake_fetch, today=date(2026, 12, 25))
            self.assertEqual(len(calls), 1)
            self.assertEqual(len(pd.read_csv(csv)), len(payload["rows"]))
            site = root / "docs/buffett.html"
            build(source, site)
            html = site.read_text(encoding="utf-8")
            self.assertIn('const D={', html)
            self.assertNotIn('/*__BUFFETT_DATA__*/{}', html)
            self.assertIn(payload["stats"]["latest_date"], html)
            corrupted = json.loads(source.read_text(encoding="utf-8"))
            corrupted["rows"][-1]["buffett"] = 999
            with self.assertRaisesRegex(ValueError, "不一致"):
                check_payload(corrupted)

    def test_portal_links_require_all_pages(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "docs/index.html"
            dest.parent.mkdir()
            for name in ("margin.html", "valuation.html", "relative_valuation.html", "buffett.html", "risk.html", "sentiment.html", "congestion.html", "pe_screener.html"):
                (dest.parent / name).write_text("<html></html>", encoding="utf-8")
            build_portal(ROOT / "portal_template.html", dest)
            text = dest.read_text(encoding="utf-8")
            for name in ("margin.html", "valuation.html", "relative_valuation.html", "buffett.html", "risk.html", "sentiment.html", "congestion.html", "pe_screener.html"):
                self.assertIn(f'href="{name}"', text)
            self.assertIn("待开发", text)
            (dest.parent / "buffett.html").unlink()
            with self.assertRaisesRegex(ValueError, "buffett.html"):
                build_portal(ROOT / "portal_template.html", dest)

    def test_buffett_rejects_truncated_short_series_for_10y_publish(self):
        from unittest import mock
        import buffett.build as bbuild
        import buffett.fetch as bfetch

        # M6: 30 个交易日（约 1.5 个月）截断序列在 10 年发布门禁下必须被拒绝
        short_raw = sample(count=30)
        with self.assertRaisesRegex(ValueError, "不足|跨度"):
            normalize(short_raw, years=10, today=date(2026, 12, 5), min_publish_rows=1800)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out_json = root / "buffett.json"
            out_csv = root / "buffett.csv"
            out_html = root / "buffett.html"
            # 通过 fetch.main() 走默认生产 10 年门禁：30 天截断数据必须返回 1 且不落盘
            with mock.patch("sys.argv", ["fetch.py", "--years", "10", "--output", str(out_json), "--csv", str(out_csv)]), \
                 mock.patch.object(bfetch, "fetch_and_save", wraps=bfetch.fetch_and_save):
                # 注入 akshare 假数据
                fake_ak = mock.Mock()
                fake_ak.stock_buffett_index_lg.return_value = short_raw
                with mock.patch.dict("sys.modules", {"akshare": fake_ak}):
                    rc = bfetch.main()
            self.assertEqual(rc, 1)
            self.assertFalse(out_json.exists())

            # build.main() 面对仅 30 条却标称 years=10 的 JSON 同样必须拒绝
            sub, st = normalize(short_raw, years=10, today=date(2026, 12, 5))
            payload = bfetch.prepare_payload(sub, st)
            out_json.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            with mock.patch("sys.argv", ["build.py", "--input", str(out_json), "--output", str(out_html)]):
                rc_build = bbuild.main()
            self.assertEqual(rc_build, 1)
            self.assertFalse(out_html.exists())


if __name__ == "__main__":
    unittest.main()
