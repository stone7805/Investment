# -*- coding: utf-8 -*-
"""恐慌贪心指标离线单测：不依赖外网与 data/ 运行时文件。

运行：在仓库根目录 python -m unittest tests.test_sentiment -v
或包内根目录 python -m unittest discover -s tests -v
"""
import csv
import json
from pathlib import Path
import tempfile
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo
from unittest import mock

import pandas as pd

from sentiment.fetch import (bucket_counts, make_row, append_row, read_rows,
                             backfill_sh, legu_token, run, COLUMNS)
from sentiment.build import build, load_snapshot, quantile_linear, MARKER

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT = ROOT / "sentiment" / "snapshot.csv"


def synth_frames():
    up = pd.DataFrame({"股票代码": ["000001", "000002", "000003", "000004", "000005", "000006"],
                       "连涨天数": [3, 3, 4, 5, 7, 2]})
    dn = pd.DataFrame({"股票代码": ["600001", "600002", "600003", "600004"],
                       "连跌天数": [3, 4, 6, 1]})
    return up, dn


class FetchTests(unittest.TestCase):
    def test_bucket_counts(self):
        up, dn = synth_frames()
        u = bucket_counts(up, "连涨天数")
        d = bucket_counts(dn, "连跌天数")
        self.assertEqual(u, {"n3": 2, "n4": 1, "n5": 1, "n3p_count": 5})  # 7天尾部计入合计
        self.assertEqual(d, {"n3": 1, "n4": 1, "n5": 0, "n3p_count": 3})
        self.assertGreaterEqual(u["n3p_count"], u["n3"] + u["n4"] + u["n5"])

    def test_make_row_percent(self):
        up, dn = synth_frames()
        row = make_row("2026-12-24", 100, bucket_counts(up, "连涨天数"),
                       bucket_counts(dn, "连跌天数"), 3100.555)
        self.assertEqual(row["up3p"], 5.0)
        self.assertEqual(row["dn3p"], 3.0)
        self.assertEqual(row["sh"], 3100.55)  # round(3100.555,2) 银行家舍入
        self.assertEqual(row["total"], 100)

    def test_idempotent_append(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "snapshot.csv"
            up, dn = synth_frames()
            r1 = make_row("2026-12-24", 100, bucket_counts(up, "连涨天数"),
                          bucket_counts(dn, "连跌天数"), None)
            self.assertEqual(append_row(path, r1), "appended")
            r2 = dict(r1, up3p=6.0, sh=3200.0)
            self.assertEqual(append_row(path, r2), "replaced")
            rows = read_rows(path)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["up3p"], "6.0")
            self.assertEqual(rows[0]["sh"], "3200.0")
            # 再次追加无 sh 的同日行：保留已回填指数
            self.assertEqual(append_row(path, r1), "replaced")
            self.assertEqual(read_rows(path)[0]["sh"], "3200.0")
            # 乱序日期拒绝
            with self.assertRaises(ValueError):
                append_row(path, dict(r1, date="2026-12-23"))

    def test_backfill_sh(self):
        rows = [{"date": "2024-01-02", "sh": ""},
                {"date": "2024-01-03", "sh": "2900.00"},
                {"date": "2024-01-04", "sh": ""}]
        n = backfill_sh(rows, {"2024-01-02": 2962.28, "2024-01-03": 9999.0,
                               "2024-01-04": 2950.0})
        self.assertEqual(n, 2)
        self.assertEqual(rows[0]["sh"], "2962.28")
        self.assertEqual(rows[1]["sh"], "2900.00")  # 已有值不覆盖

    def test_legu_token_md5(self):
        from datetime import date
        import hashlib
        d = date(2026, 12, 24)
        self.assertEqual(legu_token(d), hashlib.md5(b"2026-12-24").hexdigest())

    def test_run_skips_weekend_and_preclose(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "snapshot.csv"
            bj = ZoneInfo("Asia/Shanghai")
            weekend = datetime(2026, 12, 26, 16, 0, tzinfo=bj)   # 周六
            preclose = datetime(2026, 12, 24, 9, 30, tzinfo=bj)  # 周四盘前
            for now in (weekend, preclose):
                self.assertEqual(run(path, now=now), 0)
                self.assertFalse(path.exists())

    def test_run_all_sources_fail_no_write(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "snapshot.csv"
            bj = ZoneInfo("Asia/Shanghai")
            after_close = datetime(2026, 12, 24, 15, 30, tzinfo=bj)
            with mock.patch("sentiment.fetch.fetch_ths_snapshot",
                            side_effect=RuntimeError("net down")), \
                 mock.patch("sentiment.fetch.fetch_legu_snapshot",
                            side_effect=RuntimeError("net down")), \
                 mock.patch("sentiment.fetch.time.sleep"), \
                 mock.patch.dict("os.environ", {"GITHUB_ACTIONS": ""}):
                self.assertEqual(run(path, now=after_close), 0)
            self.assertFalse(path.exists())

    def test_hard_timeout_raises(self):
        from sentiment.fetch import _hard_timeout
        import time as _t

        @_hard_timeout(0.2)
        def slow():
            _t.sleep(2)
            return 1

        with self.assertRaises(TimeoutError):
            slow()

        @_hard_timeout(2)
        def fast():
            return 42

        self.assertEqual(fast(), 42)

    def test_run_ci_fail_returns_nonzero(self):
        after_close = datetime(2026, 12, 24, 15, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.csv"
            with mock.patch("sentiment.fetch.fetch_ths_snapshot",
                            side_effect=RuntimeError("net down")), \
                 mock.patch("sentiment.fetch.fetch_legu_snapshot",
                            side_effect=RuntimeError("net down")), \
                 mock.patch("sentiment.fetch.time.sleep"), \
                 mock.patch.dict("os.environ", {"GITHUB_ACTIONS": "true"}):
                self.assertEqual(run(path, now=after_close), 1)
            self.assertFalse(path.exists())

    def test_run_mock_success_appends(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "snapshot.csv"
            bj = ZoneInfo("Asia/Shanghai")
            after_close = datetime(2026, 12, 24, 15, 30, tzinfo=bj)
            up, dn = synth_frames()
            with mock.patch("sentiment.fetch.fetch_ths_snapshot",
                            return_value=(bucket_counts(up, "连涨天数"),
                                          bucket_counts(dn, "连跌天数"))), \
                 mock.patch("sentiment.fetch.fetch_total_a",
                            return_value=(5300, "mock东财")), \
                 mock.patch("sentiment.fetch.fetch_sh_closes",
                            return_value={"2026-12-24": 3300.0}), \
                 mock.patch("sentiment.fetch.time.sleep"):
                self.assertEqual(run(path, now=after_close), 0)
            rows = read_rows(path)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["date"], "2026-12-24")
            self.assertEqual(rows[0]["total"], "5300")
            self.assertEqual(rows[0]["sh"], "3300.0")

    def test_run_skips_holiday_when_sh_missing_today(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "snapshot.csv"
            bj = ZoneInfo("Asia/Shanghai")
            holiday = datetime(2026, 10, 1, 15, 30, tzinfo=bj)  # 周四法定节假日
            up, dn = synth_frames()
            with mock.patch("sentiment.fetch.fetch_ths_snapshot",
                            return_value=(bucket_counts(up, "连涨天数"),
                                          bucket_counts(dn, "连跌天数"))), \
                 mock.patch("sentiment.fetch.fetch_total_a",
                            return_value=(5300, "mock东财")), \
                 mock.patch("sentiment.fetch.fetch_sh_closes",
                            return_value={"2026-09-30": 3300.0}), \
                 mock.patch("sentiment.fetch.time.sleep"):
                self.assertEqual(run(path, now=holiday), 0)
            self.assertFalse(path.exists())

    def test_fetch_ths_direct_new_url_and_dedup(self):
        from sentiment.fetch import fetch_ths_direct
        seen_urls = []

        class FakeResp:
            def __init__(self, html):
                self.status_code = 200
                self.content = html.encode("gb18030")
                self.text = html

        up_p1 = (
            '<span class="page_info">1/2</span>'
            '<table><tr><th>股票代码</th><th>连涨天数</th></tr>'
            '<tr><td>000001</td><td>5</td></tr>'
            '<tr><td>000002</td><td>4</td></tr></table>'
        )
        up_p2 = (
            '<table><tr><th>股票代码</th><th>连涨天数</th></tr>'
            '<tr><td>000002</td><td>4</td></tr>'
            '<tr><td>000003</td><td>3</td></tr></table>'
        )
        dn_p1 = (
            '<span class="page_info">1/1</span>'
            '<table><tr><th>股票代码</th><th>连跌天数</th></tr>'
            '<tr><td>600001</td><td>6</td></tr>'
            '<tr><td>600002</td><td>3</td></tr></table>'
        )

        def fake_get(_sess, url, **kwargs):
            seen_urls.append(url)
            if "/rank/lxsz/" in url and "/page/1/" in url:
                return FakeResp(up_p1)
            if "/rank/lxsz/" in url and "/page/2/" in url:
                return FakeResp(up_p2)
            if "/rank/lxxd/" in url and "/page/1/" in url:
                return FakeResp(dn_p1)
            raise AssertionError(f"unexpected url: {url}")

        with mock.patch("sentiment.fetch._make_ths_v_generator", return_value=lambda: "tok"), \
             mock.patch("requests.Session.get", fake_get), \
             mock.patch("sentiment.fetch.time.sleep"):
            up, dn = fetch_ths_direct()

        self.assertTrue(all("/free/1/" not in u for u in seen_urls))
        self.assertEqual(up, {"n3": 1, "n4": 1, "n5": 1, "n3p_count": 3})
        self.assertEqual(dn, {"n3": 1, "n4": 0, "n5": 0, "n3p_count": 2})

    def test_fetch_total_a_uses_sina_count(self):
        from sentiment.fetch import fetch_total_a

        class FakeResp:
            text = '"5584"'

            def raise_for_status(self):
                pass

        with mock.patch("requests.get", return_value=FakeResp()):
            n, note = fetch_total_a()
        self.assertEqual(n, 5584)
        self.assertIn("新浪", note)

    def test_run_refuses_write_when_sh_fetch_fails_on_potential_holiday(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "snapshot.csv"
            bj = ZoneInfo("Asia/Shanghai")
            holiday = datetime(2026, 10, 1, 15, 30, tzinfo=bj)
            up, dn = synth_frames()
            with mock.patch("sentiment.fetch.fetch_ths_snapshot",
                            return_value=(bucket_counts(up, "连涨天数"),
                                          bucket_counts(dn, "连跌天数"))), \
                 mock.patch("sentiment.fetch.fetch_total_a", return_value=(5300, "mock")), \
                 mock.patch("sentiment.fetch.fetch_sh_closes", side_effect=TimeoutError("sh down")), \
                 mock.patch("sentiment.fetch.time.sleep"), \
                 mock.patch.dict("os.environ", {"GITHUB_ACTIONS": "true"}):
                rc = run(path, now=holiday)
            self.assertEqual(rc, 1)
            self.assertFalse(path.exists())

    def test_fetch_sh_closes_paginates_beyond_800_bars_and_unadjusted(self):
        from datetime import date, timedelta
        from sentiment.fetch import fetch_sh_closes

        # 构造 900 个交易日（超过单次 800 根上限）
        all_days = []
        d = date(2024, 1, 2)
        while len(all_days) < 900:
            if d.weekday() < 5:
                all_days.append(d.isoformat())
            d += timedelta(days=1)
        seen_urls = []

        def fake_get(url, **kwargs):
            seen_urls.append(url)
            # 解析 param=sh000001,day,start,end,limit,...
            param = url.split("param=")[1]
            parts = param.split(",")
            p_start, p_end = parts[2], parts[3]
            sub = [x for x in all_days if p_start <= x <= p_end]
            # 模拟腾讯单次返回不超过 800 根（取末尾 800 根）
            chunk = sub[-800:]
            payload = {"data": {"sh000001": {"day": [[x, "3000", "3100.5", "3120", "2990"] for x in chunk]}}}
            resp = mock.Mock()
            resp.text = json.dumps(payload)
            resp.json.return_value = payload
            resp.raise_for_status.return_value = None
            return resp

        with mock.patch("requests.get", side_effect=fake_get), \
             mock.patch("sentiment.fetch.time.sleep"):
            closes = fetch_sh_closes(all_days[0], all_days[-1])

        self.assertEqual(len(closes), 900)
        self.assertIn(all_days[0], closes)
        self.assertIn(all_days[-1], closes)
        self.assertGreaterEqual(len(seen_urls), 2)
        self.assertTrue(all(",qfq" not in u for u in seen_urls))

    def test_bucket_counts_rejects_empty_or_dirty_and_missing_page_info(self):
        from sentiment.fetch import fetch_ths_direct

        with self.assertRaises(ValueError):
            bucket_counts(pd.DataFrame({"股票代码": [], "连涨天数": []}), "连涨天数")
        with self.assertRaises(ValueError):
            bucket_counts(pd.DataFrame({"股票代码": ["000001"], "连涨天数": ["--"]}), "连涨天数")

        # 模拟 page_info 改版消失且第 1 页最小天数仍 >= 3（存在静默截断风险）
        truncated_html = (
            '<div class="new_pager">1/12</div>'
            '<table><tr><th>股票代码</th><th>连涨天数</th></tr>'
            '<tr><td>000001</td><td>5</td></tr>'
            '<tr><td>000002</td><td>4</td></tr></table>'
        )
        fake_resp = mock.Mock(status_code=200, content=truncated_html.encode("gb18030"), text=truncated_html)
        with mock.patch("sentiment.fetch._make_ths_v_generator", return_value=lambda: "tok"), \
             mock.patch("requests.Session.get", return_value=fake_resp), \
             mock.patch("sentiment.fetch.time.sleep"):
            with self.assertRaises(ValueError):
                fetch_ths_direct()

    def test_atomic_write_uses_lf_and_ci_main_returns_nonzero_on_exception(self):
        from sentiment.fetch import atomic_write_rows, main
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "snapshot.csv"
            up, dn = synth_frames()
            r = make_row("2026-12-24", 100, bucket_counts(up, "连涨天数"),
                         bucket_counts(dn, "连跌天数"), 3100.0)
            atomic_write_rows(p, [r])
            self.assertNotIn(b"\r\n", p.read_bytes())

            with mock.patch("sentiment.fetch.run", side_effect=RuntimeError("boom")), \
                 mock.patch.dict("os.environ", {"GITHUB_ACTIONS": "true"}), \
                 mock.patch("sys.argv", ["fetch.py", "--csv", str(p)]):
                self.assertEqual(main(), 1)



class BuildTests(unittest.TestCase):
    def test_repo_snapshot_shape(self):
        with SNAPSHOT.open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertGreaterEqual(len(rows), 700)
        self.assertEqual(rows[0]["日期"] if "日期" in rows[0] else rows[0]["date"],
                         "2024-01-02")

    def test_load_and_stats(self):
        data = load_snapshot(SNAPSHOT)
        self.assertEqual(data["start"], "2024-01-02")
        self.assertGreaterEqual(data["count"], 700)
        self.assertEqual(data["count"], len(data["rows"]))
        for side in ("panic", "greed"):
            s = data[side]
            values = sorted(r["dn3p" if side == "panic" else "up3p"]
                            for r in data["rows"])
            self.assertTrue(0 < s["p10"] <= s["p50"] <= s["p90"])
            self.assertAlmostEqual(s["p10"], quantile_linear(values, .1), places=10)
            self.assertAlmostEqual(s["p50"], quantile_linear(values, .5), places=10)
            self.assertAlmostEqual(s["p90"], quantile_linear(values, .9), places=10)
            self.assertAlmostEqual(s["latest"], values and data["rows"][-1][
                "dn3p" if side == "panic" else "up3p"], places=10)
            self.assertAlmostEqual(s["latest_rank_pct"],
                                   100 * sum(v <= s["latest"] for v in values) / len(values),
                                   places=10)
            self.assertEqual(s["max"], max(values))

    def test_quantile_linear(self):
        self.assertAlmostEqual(quantile_linear([0, 10], .5), 5.0)
        self.assertAlmostEqual(quantile_linear([1, 2, 3, 4], .1), 1.3)

    def _synth_csv(self, path: Path, n=710, mutate=None):
        with path.open("w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=COLUMNS)
            w.writeheader()
            from datetime import date, timedelta
            d = date(2024, 1, 2)
            for i in range(n):
                while d.weekday() >= 5:
                    d += timedelta(days=1)
                row = {"date": d.isoformat(), "total": 5000,
                       "up3": 100, "up4": 50, "up5": 20, "up3p": round(100 * 200 / 5000, 2),
                       "dn3": 80, "dn4": 40, "dn5": 10, "dn3p": round(100 * 160 / 5000, 2),
                       "sh": ""}
                if mutate:
                    mutate(i, row)
                w.writerow(row)
                d += timedelta(days=1)

    def test_reject_bad_rows(self):
        cases = {
            "dup_date": lambda i, r: r.update(date="2024-01-02") if i == 1 else None,
            "pct_over_100": lambda i, r: r.update(up3p=120) if i == 0 else None,
            "sum_lt_parts": lambda i, r: r.update(dn3p=0.1) if i == 0 else None,
            "bad_sh": lambda i, r: r.update(sh=-5) if i == 0 else None,
            "negative_counts": lambda i, r: r.update(up3=-10, up3p=0.0) if i == 0 else None,
        }
        for name, mutate in cases.items():
            with tempfile.TemporaryDirectory() as temp, self.subTest(case=name):
                src = Path(temp) / "s.csv"
                self._synth_csv(src, mutate=mutate)
                with self.assertRaises(ValueError):
                    load_snapshot(src)
        with tempfile.TemporaryDirectory() as temp:
            src = Path(temp) / "s.csv"
            self._synth_csv(src, n=100)
            with self.assertRaises(ValueError):
                load_snapshot(src)

    def test_build_injection(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "sentiment.html"
            payload = build(SNAPSHOT, target)
            html = target.read_text(encoding="utf-8")
            self.assertNotIn(MARKER, html)
            self.assertIn('href="index.html"', html)
            self.assertIn('"panic":', html)
            self.assertIn('"greed":', html)
            self.assertIn(f'"count":{payload["count"]}', html)
            self.assertNotIn("<script>alert", html)
            # 提取注入 JSON 验证可解析且 allow_nan
            start = html.index("const D=") + len("const D=")
            end = html.index(";\n", start)
            parsed = json.loads(html[start:end])
            self.assertEqual(parsed["count"], payload["count"])
            self.assertEqual(len(parsed["rows"]), payload["count"])
            # sh 已回填真实上证指数：应为正数；若未回填则允许 null（断线不补零）
            sh0 = parsed["rows"][0]["sh"]
            self.assertTrue(sh0 is None or (isinstance(sh0, (int, float)) and sh0 > 0))
            self.assertGreater(target.stat().st_size, 50_000)


if __name__ == "__main__":
    unittest.main()