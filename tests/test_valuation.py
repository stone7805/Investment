import json
import tempfile
import unittest
from datetime import date
from pathlib import Path

import pandas as pd

from valuation.build import build
from valuation.fetch import load_config, normalize, fetch_all


class ValuationTests(unittest.TestCase):
    def test_config(self):
        items = load_config(Path(__file__).resolve().parents[1] / "valuation/indexes.json")
        self.assertEqual(len(items), 3)
        self.assertEqual(items[0]["code"], "930901")

    def test_normalize(self):
        frame = pd.DataFrame({"日期": ["2026-11-03", "2026-11-02"], "指数代码": ["930901", "930901"], "指数中文简称": ["动漫游戏", "动漫游戏"], "滚动市盈率": [28.5, 29.2]})
        clean = normalize(frame, "930901", date(2026, 1, 1), date(2026, 11, 5))
        self.assertEqual(len(clean), 2)
        self.assertEqual(clean.iloc[0]["滚动市盈率"], 29.2)

    def test_fetch_serial_and_latest_nonnull(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config = root / "list.json"
            config.write_text(json.dumps([{"code": "930901", "name": "动漫游戏", "category": "主题"}], ensure_ascii=False), encoding="utf-8")
            called = []
            def fake_fetcher(**kwargs):
                called.append(kwargs)
                return pd.DataFrame({"日期": ["2026-11-02", "2026-11-03"],
                                     "指数代码": ["930901", "930901"],
                                     "指数中文简称": ["动漫游戏", "动漫游戏"],
                                     "滚动市盈率": [28.5, None]})
            path = root / "valuation.json"
            fetch_all(config, path, 5, date(2026, 11, 4), fetcher=fake_fetcher)
            result = json.loads(path.read_text(encoding="utf-8"))["indexes"]["930901"]
            self.assertEqual(len(called), 1)
            self.assertEqual(result["latest"], "2026-11-02")
            self.assertEqual(result["valid"], 1)

    def test_build_and_navigation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "data.json"
            source.write_text(json.dumps({"indexes": {"930901": {"code": "930901", "name": "中证动漫游戏", "category": "主题指数", "rows": [{"date": "2026-11-03", "pe": 28.5}]}}}, ensure_ascii=False), encoding="utf-8")
            out = root / "valuation.html"
            build(source, out)
            self.assertIn("中证动漫游戏", out.read_text(encoding="utf-8"))
            portal = (Path(__file__).resolve().parents[1] / "portal_template.html").read_text(encoding="utf-8")
            self.assertIn('href="margin.html"', portal)
            self.assertIn('href="valuation.html"', portal)

    def test_normalize_rejects_inf_nonpositive_stale_and_future(self):
        # 含 inf 必须拒绝
        frame_inf = pd.DataFrame({
            "日期": ["2026-11-02"], "指数代码": ["930901"],
            "指数中文简称": ["动漫游戏"], "滚动市盈率": [float("inf")],
        })
        with self.assertRaises(ValueError):
            normalize(frame_inf, "930901", date(2026, 1, 1), date(2026, 11, 5))

        # 负值/零值 PE 应视为无效（转 NaN），全非正必须报错
        frame_neg = pd.DataFrame({
            "日期": ["2026-11-02", "2026-11-03"], "指数代码": ["930901", "930901"],
            "指数中文简称": ["动漫游戏", "动漫游戏"], "滚动市盈率": [-12.0, 0.0],
        })
        with self.assertRaises(ValueError):
            normalize(frame_neg, "930901", date(2026, 1, 1), date(2026, 11, 5))

        # 混合负值/零值/正值时，仅保留正值为有效 PE（非正转 NaN）
        frame_mix = pd.DataFrame({
            "日期": ["2026-11-02", "2026-11-03", "2026-11-04"],
            "指数代码": ["930901", "930901", "930901"],
            "指数中文简称": ["动漫游戏", "动漫游戏", "动漫游戏"],
            "滚动市盈率": [-10.0, 0.0, 25.0],
        })
        clean = normalize(frame_mix, "930901", date(2026, 1, 1), date(2026, 11, 5))
        self.assertTrue(pd.isna(clean.iloc[0]["滚动市盈率"]))
        self.assertTrue(pd.isna(clean.iloc[1]["滚动市盈率"]))
        self.assertEqual(clean.iloc[2]["滚动市盈率"], 25.0)

        # 超过 14 天过期数据拒绝
        frame_stale = pd.DataFrame({
            "日期": ["2023-05-04"], "指数代码": ["930901"],
            "指数中文简称": ["动漫游戏"], "滚动市盈率": [18.5],
        })
        with self.assertRaisesRegex(ValueError, "过期|滞后"):
            normalize(frame_stale, "930901", date(2021, 11, 5), date(2026, 11, 5))

    def test_build_rejects_duplicate_dates_and_nonpositive_pe(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            out = root / "valuation.html"

            # 重复日期拒绝
            dup_src = root / "dup.json"
            dup_src.write_text(json.dumps({"indexes": {"930901": {
                "code": "930901", "name": "中证动漫游戏", "category": "主题指数",
                "rows": [{"date": "2026-11-03", "pe": 28.5}, {"date": "2026-11-03", "pe": 28.5}],
            }}}, ensure_ascii=False), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "重复"):
                build(dup_src, out)

            # 负值/零值 PE 拒绝
            neg_src = root / "neg.json"
            neg_src.write_text(json.dumps({"indexes": {"930901": {
                "code": "930901", "name": "中证动漫游戏", "category": "主题指数",
                "rows": [{"date": "2026-11-02", "pe": -5.0}, {"date": "2026-11-03", "pe": 28.5}],
            }}}, ensure_ascii=False), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "非正|无效"):
                build(neg_src, out)


if __name__ == "__main__":
    unittest.main()
