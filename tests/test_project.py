import tempfile
import unittest
from pathlib import Path

import pandas as pd

from build_site import COLUMNS, build
from eastmoney_margin_5y_mergechatgpt import (
    EastmoneyDataError, percentile_rank, prepare_merged_data, safe_ratio_percent,
    validate_result,
)
from datetime import date


class ProjectTests(unittest.TestCase):
    def test_ratio_and_percentile(self):
        ratio = safe_ratio_percent(pd.Series([6, 0]), pd.Series([100, 0]))
        self.assertAlmostEqual(float(ratio.iloc[0]), 6.0)
        self.assertTrue(pd.isna(ratio.iloc[1]))
        rank = percentile_rank(pd.Series([2, 2, 4]))
        self.assertAlmostEqual(rank.iloc[0], 50.0)
        self.assertAlmostEqual(rank.iloc[2], 100.0)

    def test_missing_nullable_ratio_has_no_percentile(self):
        ratio = pd.Series([pd.NA, 5.8, 6.2], dtype="Float64")
        ranks = percentile_rank(ratio)
        self.assertTrue(pd.isna(ranks.iloc[0]))
        self.assertAlmostEqual(float(ranks.iloc[1]), 50.0)
        self.assertAlmostEqual(float(ranks.iloc[2]), 100.0)
        self.assertTrue(percentile_rank(pd.Series([pd.NA], dtype="Float64")).isna().all())
        self.assertTrue(percentile_rank(pd.Series([], dtype="Float64")).empty)

    def test_outer_join_new_index_date_does_not_invent_rank(self):
        total = pd.DataFrame({"DIM_DATE": pd.to_datetime(["2026-11-11", "2026-11-10"]),
                              "NEW": [4076, 4060], "ZDF": [0.4, 0.2]})
        account = pd.DataFrame({"STATISTICS_DATE": pd.to_datetime(["2026-11-10"]),
                                "FIN_BALANCE": [22656.5], "FIN_BUY_AMT": [1318.6],
                                "MARGIN_BALANCE": [22700.0],
                                "INVESTOR_NUM": [200], "MARGINLIAB_INVESTOR_NUM": [1000],
                                "AVG_GUARANTEE_RATIO": [220]})
        merged, _ = prepare_merged_data(total, account)
        validate_result(merged, account, date(2026, 11, 9), date(2026, 11, 11))
        latest = merged.loc[merged["交易日期"] == pd.Timestamp("2026-11-11")].iloc[0]
        self.assertTrue(pd.isna(latest["当日融资买入额占融资余额比例"]))
        self.assertTrue(pd.isna(latest["当日融资买入额占融资余额比例近五年百分位"]))
        self.assertEqual(latest["收盘-沪深300"], 4076)
        broken = merged.copy()
        broken.loc[broken["交易日期"] == pd.Timestamp("2026-11-11"),
                   "当日融资买入额占融资余额比例近五年百分位"] = 0.1
        with self.assertRaises(EastmoneyDataError):
            validate_result(broken, account, date(2026, 11, 9), date(2026, 11, 11))

    def test_build_site(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rows = []
            for day in ["2026-11-02", "2026-11-03"]:
                row = {column: 42.0 for column in COLUMNS}
                row["交易日期"] = day
                rows.append(row)
            source = root / "sample.xlsx"
            pd.DataFrame(rows).to_excel(source, sheet_name="合并分析", index=False)
            target = root / "index.html"
            build(source, target)
            html = target.read_text(encoding="utf-8")
            self.assertIn("2026-11-03", html)
            self.assertIn("const D=[", html)
            self.assertNotIn("/*__DATA__*/[]", html)
            # 二次门禁：基础值为空但百分位有值时，网页不能发布。
            rows[1]["当日融资买入额占融资余额比例"] = None
            pd.DataFrame(rows).to_excel(source, sheet_name="合并分析", index=False)
            with self.assertRaisesRegex(ValueError, "缺失日期不一致"):
                build(source, target)

    def test_margin_causal_rolling_percentile_has_no_lookahead_bias(self):
        # M1(选2): 历史日百分位仅依赖 [t-5y, t]，加入未来 2026 数据后 2022-01-07 百分位不得变化
        early_dates = pd.to_datetime(["2022-01-04", "2022-01-05", "2022-01-06", "2022-01-07"])
        future_dates = pd.to_datetime(["2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31"])

        def _make_frames(dates, buy_amts):
            tot = pd.DataFrame({"DIM_DATE": dates, "NEW": [4000.0] * len(dates), "ZDF": [0.1] * len(dates)})
            acc = pd.DataFrame({
                "STATISTICS_DATE": dates,
                "DATE_MARK": ["T"] * len(dates),
                "FIN_BALANCE": [1000.0] * len(dates),
                "FIN_BUY_AMT": buy_amts,
                "MARGIN_BALANCE": [1050.0] * len(dates),
                "INVESTOR_NUM": [200] * len(dates),
                "MARGINLIAB_INVESTOR_NUM": [1000] * len(dates),
                "AVG_GUARANTEE_RATIO": [220.0 + i for i in range(len(dates))],
            })
            return tot, acc

        tot1, acc1 = _make_frames(early_dates, [50.0, 60.0, 70.0, 80.0])
        m1, _ = prepare_merged_data(tot1, acc1)
        # 保留 DATE_MARK 原始字符串，不得被强转 NaN
        self.assertTrue((m1["日期标记"] == "T").all())
        p_without_future = float(
            m1.loc[m1["交易日期"] == pd.Timestamp("2022-01-07"), "当日融资买入额占融资余额比例近五年百分位"].iloc[0]
        )

        all_dates = early_dates.append(future_dates)
        tot2, acc2 = _make_frames(all_dates, [50.0, 60.0, 70.0, 80.0, 200.0, 210.0, 220.0, 230.0])
        m2, _ = prepare_merged_data(tot2, acc2)
        p_with_future = float(
            m2.loc[m2["交易日期"] == pd.Timestamp("2022-01-07"), "当日融资买入额占融资余额比例近五年百分位"].iloc[0]
        )
        self.assertAlmostEqual(p_without_future, p_with_future, places=10)

        # 验证窗口外旧数据在超过 5 年后被滚动剔除
        long_dates = pd.to_datetime(["2020-01-06", "2026-01-07"])
        tot3, acc3 = _make_frames(long_dates, [500.0, 50.0])
        m3, _ = prepare_merged_data(tot3, acc3, window_years=5, display_start_date=date(2021, 1, 7))
        self.assertEqual(len(m3), 1)
        # 2020-01-06 已滑出 [2021-01-07, 2026-01-07] 五年窗，仅剩自身 1 条 -> 100%
        self.assertAlmostEqual(float(m3.iloc[0]["当日融资买入额占融资余额比例近五年百分位"]), 100.0, places=6)

    def test_margin_rejects_all_nan_negative_denom_and_pagination_truncation(self):
        from unittest import mock
        import eastmoney_margin_5y_mergechatgpt as em

        # H4: 负分母必须置空，且全空列必须被 validate_result 和 build_site 拒绝
        neg_ratio = safe_ratio_percent(pd.Series([50.0]), pd.Series([-100.0]))
        self.assertTrue(pd.isna(neg_ratio.iloc[0]))

        tot = pd.DataFrame({"DIM_DATE": pd.to_datetime(["2026-12-30", "2026-12-31"]), "NEW": ["-", "-"], "ZDF": ["-", "-"]})
        acc = pd.DataFrame({
            "STATISTICS_DATE": pd.to_datetime(["2026-12-30", "2026-12-31"]),
            "FIN_BALANCE": ["-", "-"], "FIN_BUY_AMT": ["-", "-"], "MARGIN_BALANCE": ["-", "-"],
            "INVESTOR_NUM": ["-", "-"], "MARGINLIAB_INVESTOR_NUM": ["-", "-"], "AVG_GUARANTEE_RATIO": ["-", "-"],
        })
        merged, _ = prepare_merged_data(tot, acc)
        with self.assertRaises(EastmoneyDataError):
            validate_result(merged, acc, date(2026, 12, 1), date(2026, 12, 31))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            all_null_rows = [{c: None for c in COLUMNS} for _ in range(2)]
            all_null_rows[0]["交易日期"] = "2026-12-30"
            all_null_rows[1]["交易日期"] = "2026-12-31"
            src = root / "null.xlsx"
            pd.DataFrame(all_null_rows).to_excel(src, sheet_name="合并分析", index=False)
            with self.assertRaises(ValueError):
                build(src, root / "margin.html")

        # H5: 分页空页或总条数不符必须报错
        p1 = {"success": True, "result": {"pages": 2, "count": 2, "data": [{"DIM_DATE": "2026-12-31", "NEW": 4000, "ZDF": 0.5}]}}
        p2_empty = {"success": True, "result": {"pages": 2, "count": 2, "data": []}}
        with mock.patch.object(em, "get_json", side_effect=[p1, p2_empty]), \
             mock.patch.object(em.time, "sleep"):
            with self.assertRaises(EastmoneyDataError):
                em.fetch_report(**em.TOTAL_REPORT, start_date=date(2026, 12, 1), end_date=date(2026, 12, 31), display_name="测试")

        p1_no_pages = {"success": True, "result": {"pages": None, "count": 1200, "data": [{"DIM_DATE": "2026-12-31", "NEW": 4000, "ZDF": 0.5}]}}
        with mock.patch.object(em, "get_json", return_value=p1_no_pages):
            with self.assertRaises(EastmoneyDataError):
                em.fetch_report(**em.TOTAL_REPORT, start_date=date(2026, 12, 1), end_date=date(2026, 12, 31), display_name="测试")

    def test_margin_deterministic_html_and_atomic_excel_export(self):
        from unittest import mock
        import eastmoney_margin_5y_mergechatgpt as em

        # M7: build_site 对同一 Excel 多次构建应产出完全一致的 HTML（无分钟级时钟噪声）
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rows = []
            for day in ["2026-11-02", "2026-11-03"]:
                row = {column: 42.0 for column in COLUMNS}
                row["交易日期"] = day
                rows.append(row)
            source = root / "sample.xlsx"
            pd.DataFrame(rows).to_excel(source, sheet_name="合并分析", index=False)
            out1, out2 = root / "m1.html", root / "m2.html"
            build(source, out1)
            build(source, out2)
            self.assertEqual(out1.read_bytes(), out2.read_bytes())
            self.assertIn("页面构建：2026-11-03", out1.read_text(encoding="utf-8"))

            # M8: export_excel 中途失败不得损坏既有 xlsx
            target_xlsx = root / "out.xlsx"
            target_xlsx.write_bytes(b"ORIGINAL_VALID_XLSX_SENTINEL")
            df = pd.DataFrame([{"交易日期": pd.Timestamp("2026-12-31"), "收盘-沪深300": 4000.0}])
            with mock.patch.object(em, "style_main_sheet", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    em.export_excel(df, [{"输出列名": "交易日期", "来源字段": "DIM_DATE", "说明": "日期"}], target_xlsx, date(2026, 1, 1), date(2026, 12, 31))
            self.assertEqual(target_xlsx.read_bytes(), b"ORIGINAL_VALID_XLSX_SENTINEL")


if __name__ == "__main__":
    unittest.main()
