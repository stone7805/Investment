# -*- coding: utf-8 -*-
"""沪深300ETF风险指标自动日更与同花顺校准离线单测。"""
from __future__ import annotations

import csv
from datetime import date, datetime
from decimal import Decimal
import io
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

import pandas as pd

from risk_indicator.auto_update import (
    AUTO_CAP_COLS,
    compute_float_cap,
    parse_cons_xls,
    parse_tencent_quotes,
    read_auto_caps,
    synthesize_ready_rows,
    upsert_auto_cap,
)
from risk_indicator.build import FIELDS, load_snapshot
from risk_indicator.fetch_etf import fetch_shares_szse
from risk_indicator.weekly_update import MARKET_COLS, prepare

ROOT = Path(__file__).resolve().parents[1]
SNAP = ROOT / "risk_indicator" / "ratio_snapshot.csv"
BJ = ZoneInfo("Asia/Shanghai")


def _make_quote(
    code: str,
    name: str,
    price: str,
    prev_close: str,
    vol: str,
    ts: str,
    float_mv_yi: str,
    float_shares: str,
) -> list[str]:
    fields = [""] * 88
    fields[1] = name
    fields[2] = code
    fields[3] = price
    fields[4] = prev_close
    fields[6] = vol
    fields[30] = ts
    fields[44] = float_mv_yi
    fields[45] = float_mv_yi
    fields[72] = float_shares
    return fields


class _FakeSheet:
    def __init__(self, rows: list[list[object]]):
        self._rows = rows
        self.nrows = len(rows)

    def row_values(self, idx: int) -> list[object]:
        return self._rows[idx]


class _FakeBook:
    def __init__(self, rows: list[list[object]]):
        self._sheet = _FakeSheet(rows)

    def sheet_by_index(self, idx: int) -> _FakeSheet:
        assert idx == 0
        return self._sheet


def _cons_rows(count: int = 300, cons_date: str = "20261228") -> list[list[object]]:
    header = [
        "日期Date",
        "指数代码 Index Code",
        "指数名称 Index Name",
        "指数英文名称Index Name(Eng)",
        "成份券代码Constituent Code",
        "成份券名称Constituent Name",
        "成份券英文名称Constituent Name(Eng)",
        "交易所Exchange",
        "交易所英文名称Exchange(Eng)",
    ]
    rows: list[list[object]] = [header]
    for i in range(count):
        if i < 150:
            code = f"{600000 + i:06d}"
            exch = "上海证券交易所"
        else:
            code = f"{1 + i - 150:06d}"
            exch = "深圳证券交易所"
        rows.append([cons_date, "000300", "沪深300", "CSI 300", code, f"股票{i}", f"S{i}", exch, "EX"])
    return rows


def _make_constituents(count: int = 300) -> list[tuple[str, str]]:
    out = []
    for i in range(count):
        if i < 150:
            code = f"{600000 + i:06d}"
            out.append((f"sh{code}", code))
        else:
            code = f"{1 + i - 150:06d}"
            out.append((f"sz{code}", code))
    return out


class AutoRiskTests(unittest.TestCase):
    def test_parse_cons_xls_and_count_validation(self):
        with mock.patch("risk_indicator.auto_update.xlrd.open_workbook", return_value=_FakeBook(_cons_rows(300))):
            cons_date, items = parse_cons_xls(b"dummy")
        self.assertEqual(cons_date, "2026-12-28")
        self.assertEqual(len(items), 300)
        self.assertEqual(items[0], ("sh600000", "600000"))
        self.assertEqual(items[150], ("sz000001", "000001"))

        with mock.patch("risk_indicator.auto_update.xlrd.open_workbook", return_value=_FakeBook(_cons_rows(299))):
            with self.assertRaisesRegex(ValueError, "非300"):
                parse_cons_xls(b"dummy")

        bad_dup = _cons_rows(300)
        bad_dup[-1][4] = bad_dup[1][4]
        with mock.patch("risk_indicator.auto_update.xlrd.open_workbook", return_value=_FakeBook(bad_dup)):
            with self.assertRaisesRegex(ValueError, "重复"):
                parse_cons_xls(b"dummy")

    def test_compute_float_cap_active_suspended_gates(self):
        constituents = _make_constituents(300)
        quotes: dict[str, list[str]] = {}
        # 299 active stocks: price=10.0, float_shares=1e9 -> 100亿 each
        # 1 suspended stock (price=0, prev_close=10.0, float_shares=1e9) -> 100亿
        # Total = 300 * 100亿 = 30000亿
        for idx, (sym, code) in enumerate(constituents):
            if idx == 0:
                quotes[sym] = _make_quote(code, f"S{idx}", "0.00", "10.00", "0", "20261228150000", "100.00", "1000000000")
            elif idx == 1:
                # 全天停牌但保留前日收盘价、成交量为0
                quotes[sym] = _make_quote(code, f"S{idx}", "10.00", "10.00", "0", "20261225150000", "100.00", "1000000000")
            else:
                quotes[sym] = _make_quote(code, f"S{idx}", "10.00", "9.90", "1000", "20261228161400", "100.00", "1000000000")
        idx_q = _make_quote("000300", "沪深300", "3910.00", "3902.84", "10000", "20261228161409", "30000.00", "")
        after_close = datetime(2026, 12, 28, 15, 37, tzinfo=BJ)
        record = compute_float_cap("2026-12-28", constituents, quotes, idx_q, now=after_close)
        assert record is not None
        self.assertEqual(record["date"], "2026-12-28")
        self.assertEqual(record["float_mv"], "3000000000000.00")
        self.assertEqual(record["constituent_count"], "300")

        # 盘前（< 15:05 CST）跳过当日快照
        pre_close = datetime(2026, 12, 28, 15, 1, tzinfo=BJ)
        self.assertIsNone(compute_float_cap("2026-12-28", constituents, quotes, idx_q, now=pre_close))

        # 指数时间戳早于 15:00 跳过
        idx_midday = _make_quote("000300", "沪深300", "3910.00", "3902.84", "10000", "20261228113000", "30000.00", "")
        self.assertIsNone(compute_float_cap("2026-12-28", constituents, quotes, idx_midday, now=after_close))

        # 交叉校验差异超过 0.5% 时拒绝
        idx_bad = _make_quote("000300", "沪深300", "3910.00", "3902.84", "10000", "20261228161409", "30500.00", "")
        with self.assertRaisesRegex(ValueError, "差异过大"):
            compute_float_cap("2026-12-28", constituents, quotes, idx_bad, now=after_close)

        # 解析腾讯返回文本
        raw_text = 'v_sh000300="1~沪深300~000300~3910.00~3902.84";'
        parsed = parse_tencent_quotes(raw_text)
        self.assertEqual(parsed["sh000300"][2], "000300")

    def test_upsert_auto_cap_idempotent_and_skips_existing(self):
        with tempfile.TemporaryDirectory() as tmp:
            auto_path = Path(tmp) / "auto_float_cap.csv"
            rec = {
                "date": "2026-12-28",
                "float_mv": "48200000000000.00",
                "constituent_count": "300",
                "cons_date": "2026-12-28",
                "index_float_mv_yi": "482000.00",
                "source": "csindex_cons+tencent",
            }
            self.assertEqual(upsert_auto_cap(auto_path, rec, skip_dates={"2026-12-28"}), "skipped_existing")
            self.assertFalse(auto_path.exists())

            self.assertEqual(upsert_auto_cap(auto_path, rec, skip_dates=set()), "appended")
            rec2 = dict(rec, float_mv="48210000000000.00")
            self.assertEqual(upsert_auto_cap(auto_path, rec2, skip_dates=set()), "replaced")
            loaded = read_auto_caps(auto_path)
            self.assertEqual(list(loaded), ["2026-12-28"])
            self.assertEqual(loaded["2026-12-28"]["float_mv"], "48210000000000.00")

    def _make_baseline_fixture(self, folder: Path) -> tuple[Path, Path, Path, Path]:
        snap_path = folder / "ratio_snapshot.csv"
        hist_path = folder / "market_cap_history.csv"
        auto_path = folder / "auto_float_cap.csv"
        html_path = folder / "risk.html"
        with SNAP.open("r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            rows = [next(reader) for _ in range(1200)]
        # Baseline ends at 2026-12-16
        assert rows[-1]["date"] == "2026-12-16"
        with snap_path.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(FIELDS), lineterminator="\n")
            w.writeheader()
            w.writerows(rows)
        with hist_path.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(MARKET_COLS), lineterminator="\n")
            w.writeheader()
            for r in rows:
                cap = Decimal(r["csi300_circulating_cap_yuan"])
                w.writerow({
                    "date": r["date"],
                    "total_mv": str(cap * Decimal("1.25")),
                    "float_mv": str(cap),
                    "free_float_mv": str(cap * Decimal("0.45")),
                })
        with auto_path.open("w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(AUTO_CAP_COLS), lineterminator="\n")
            w.writeheader()
        return snap_path, hist_path, auto_path, html_path

    def test_two_stage_synthesize_and_gap_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            snap, hist, auto, html = self._make_baseline_fixture(folder)
            upsert_auto_cap(auto, {
                "date": "2026-12-17",
                "float_mv": "48600000000000.00",
                "constituent_count": "300",
                "cons_date": "2026-12-17",
                "index_float_mv_yi": "486000.00",
                "source": "csindex_cons+tencent",
            }, skip_dates=set())

            # Day 1 evening: NAVs not yet published -> cleanly wait without mutating snapshot
            added, status = synthesize_ready_rows(
                snap, html, history_path=hist, auto_cap_path=auto,
                index_fetcher=lambda s, a, b: [("2026-12-17", 3992.54)],
                szse_fetcher=lambda a, b, session=None: {("2026-12-17", "159919"): 2.0e10},
                nav_fetcher=lambda s, code, a, b, p: {},
                sse_fetcher=lambda s, dates, p: (_ for _ in ()).throw(AssertionError("should stop before SSE")),
            )
            self.assertEqual((added, status), (0, "waiting_etf_data"))
            self.assertEqual(load_snapshot(snap)["end"], "2026-12-16")

            # Day 2 morning: all shares & NAVs available -> append and build HTML
            added, status = synthesize_ready_rows(
                snap, html, history_path=hist, auto_cap_path=auto,
                index_fetcher=lambda s, a, b: [("2026-12-17", 3992.54)],
                szse_fetcher=lambda a, b, session=None: {("2026-12-17", "159919"): 2.0e10},
                nav_fetcher=lambda s, code, a, b, p: {"2026-12-17": 4.0},
                sse_fetcher=lambda s, dates, p: {
                    ("2026-12-17", "510300"): 5.0e10,
                    ("2026-12-17", "510310"): 3.0e10,
                    ("2026-12-17", "510330"): 2.5e10,
                },
            )
            self.assertEqual((added, status), (1, "updated"))
            info = load_snapshot(snap)
            self.assertEqual(info["end"], "2026-12-17")
            self.assertEqual(info["count"], 1201)
            self.assertIn('"end":"2026-12-17"', html.read_text(encoding="utf-8"))

            # Gap guard: auto cap has 2026-12-21 but 2026-12-18 is missing
            upsert_auto_cap(auto, {
                "date": "2026-12-21",
                "float_mv": "48570000000000.00",
                "constituent_count": "300",
                "cons_date": "2026-12-21",
                "index_float_mv_yi": "485700.00",
                "source": "csindex_cons+tencent",
            }, skip_dates=set())
            with self.assertRaisesRegex(ValueError, "缺口保护"):
                synthesize_ready_rows(
                    snap, html, history_path=hist, auto_cap_path=auto,
                    index_fetcher=lambda s, a, b: [("2026-12-18", 3990.7), ("2026-12-21", 3987.46)],
                    szse_fetcher=lambda a, b, session=None: {},
                    nav_fetcher=lambda s, code, a, b, p: {},
                    sse_fetcher=lambda s, dates, p: {},
                )

    def test_weekly_update_calibrates_auto_row_with_threshold(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            snap, hist, auto, html = self._make_baseline_fixture(folder)
            upsert_auto_cap(auto, {
                "date": "2026-12-17",
                "float_mv": "48600000000000.00",
                "constituent_count": "300",
                "cons_date": "2026-12-17",
                "index_float_mv_yi": "486000.00",
                "source": "csindex_cons+tencent",
            }, skip_dates=set())
            synthesize_ready_rows(
                snap, html, history_path=hist, auto_cap_path=auto,
                index_fetcher=lambda s, a, b: [("2026-12-17", 3992.54)],
                szse_fetcher=lambda a, b, session=None: {("2026-12-17", "159919"): 2.0e10},
                nav_fetcher=lambda s, code, a, b, p: {"2026-12-17": 4.0},
                sse_fetcher=lambda s, dates, p: {
                    ("2026-12-17", "510300"): 5.0e10,
                    ("2026-12-17", "510310"): 3.0e10,
                    ("2026-12-17", "510330"): 2.5e10,
                },
            )
            with hist.open("r", encoding="utf-8-sig", newline="") as f:
                last_hist = list(csv.DictReader(f))[-1]
            base_line = f"{last_hist['date']},{last_hist['total_mv']},{last_hist['float_mv']},{last_hist['free_float_mv']}\n"

            # Case 1: <= 0.1% diff auto-calibrates and promotes 2026-12-17 into market_cap_history
            market_csv = folder / "ths_small.csv"
            market_csv.write_text(
                "date,total_mv,float_mv,free_float_mv\n"
                + base_line
                + "20261217,60917378891822,48605428136170,21541830211800\n",
                encoding="utf-8",
            )
            res = prepare(snap, market_csv, today=date(2026, 12, 22), history_path=hist, auto_cap_path=auto)
            assert res is not None
            self.assertEqual(res[3], 0)
            self.assertEqual(res[4], ("2026-12-17",))
            with io.TextIOWrapper(io.BytesIO(res[2]), encoding="utf-8-sig", newline="") as stream:
                promoted = list(csv.DictReader(stream))
            self.assertEqual(promoted[-1]["date"], "2026-12-17")
            self.assertEqual(promoted[-1]["float_mv"], "48605428136170")

            # Case 2: > 0.1% diff blocked until confirmed_dates explicitly includes 2026-12-17
            market_big = folder / "ths_big.csv"
            market_big.write_text(
                "date,total_mv,float_mv,free_float_mv\n"
                + base_line
                + "20261217,61500000000000,49000000000000,22000000000000\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "超过0.1%"):
                prepare(snap, market_big, today=date(2026, 12, 22), history_path=hist, auto_cap_path=auto)
            res_ok = prepare(
                snap, market_big, today=date(2026, 12, 22), history_path=hist,
                auto_cap_path=auto, confirmed_dates=frozenset({"2026-12-17"}),
            )
            assert res_ok is not None
            self.assertEqual(res_ok[4], ("2026-12-17",))

    def test_fetch_shares_szse_filtered_xlsx(self):
        df = pd.DataFrame({
            "日期": ["2026-12-25", "2026-12-24"],
            "基金代码": [159919, 159919],
            "基金简称": ["沪深300ETF嘉实", "沪深300ETF嘉实"],
            "基金规模(份)": ["21,251,016,600", "21,285,216,600"],
        })
        buf = io.BytesIO()
        df.to_excel(buf, index=False, engine="openpyxl")
        xlsx_bytes = buf.getvalue()

        fake_resp = mock.Mock()
        fake_resp.content = xlsx_bytes
        fake_resp.raise_for_status.return_value = None
        fake_session = mock.Mock()
        fake_session.get.return_value = fake_resp

        shares = fetch_shares_szse("2026-12-24", "2026-12-25", session=fake_session)
        self.assertEqual(shares, {
            ("2026-12-24", "159919"): 21285216600.0,
            ("2026-12-25", "159919"): 21251016600.0,
        })
        _, kwargs = fake_session.get.call_args
        self.assertEqual(kwargs["params"]["txtDm"], "159919")
        self.assertEqual(kwargs["params"]["CATALOGID"], "scsj_fund_jjgm")

    def test_phase_a_skips_already_captured_auto_cap_date(self):
        from risk_indicator.auto_update import capture_today_float_cap

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            snap, hist, auto, _ = self._make_baseline_fixture(folder)
            upsert_auto_cap(auto, {
                "date": "2026-12-17",
                "float_mv": "48600000000000.00",
                "constituent_count": "300",
                "cons_date": "2026-12-17",
                "index_float_mv_yi": "486000.00",
                "source": "csindex_cons+tencent",
            }, skip_dates=set())

            idx_fields = _make_quote("000300", "沪深300", "3992.54", "3990.00", "10000", "20261217161409", "486000.00", "")
            idx_text = f'v_sh000300="{"~".join(idx_fields)}";'
            fake_resp = mock.Mock(content=idx_text.encode("gbk"))
            fake_resp.raise_for_status.return_value = None
            sess = mock.Mock()
            sess.get.return_value = fake_resp

            # 次日 09:17 重跑时，sh000300 仍显示 2026-12-17，不应覆盖 auto_float_cap.csv
            status = capture_today_float_cap(
                snapshot_path=snap,
                history_path=hist,
                auto_cap_path=auto,
                session=sess,
                now=datetime(2026, 12, 18, 9, 17, tzinfo=BJ),
            )
            self.assertEqual(status, "skipped_existing")
            self.assertEqual(sess.get.call_count, 1)  # 仅查指数行情即跳过，不再拉成分股

    def test_phase_b_raises_on_szse_schema_change_and_sse_date_mismatch(self):
        from risk_indicator.fetch_etf import fetch_shares_sse

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            snap, hist, auto, html = self._make_baseline_fixture(folder)
            upsert_auto_cap(auto, {
                "date": "2026-12-17",
                "float_mv": "48600000000000.00",
                "constituent_count": "300",
                "cons_date": "2026-12-17",
                "index_float_mv_yi": "486000.00",
                "source": "csindex_cons+tencent",
            }, skip_dates=set())

            # 深交所字段改版（列名变化）：必须抛错，不得当成 waiting_szse
            bad_df = pd.DataFrame({"wrong_col": [1]})
            buf = io.BytesIO()
            bad_df.to_excel(buf, index=False, engine="openpyxl")
            fake_resp = mock.Mock(content=buf.getvalue())
            fake_resp.raise_for_status.return_value = None
            fake_sess = mock.Mock()
            fake_sess.get.return_value = fake_resp
            with self.assertRaises(ValueError):
                synthesize_ready_rows(
                    snap, html, history_path=hist, auto_cap_path=auto,
                    session=fake_sess,
                    index_fetcher=lambda s, a, b: [("2026-12-17", 3992.54)],
                    szse_fetcher=fetch_shares_szse,
                    nav_fetcher=lambda s, code, a, b, p: {"2026-12-17": 4.0},
                    sse_fetcher=lambda s, dates, p: {},
                )

            # 上交所日期错位（STAT_DATE != d）：必须抛错，不得当成 waiting_etf_data
            bad_sse_resp = mock.Mock()
            bad_sse_resp.raise_for_status.return_value = None
            bad_sse_resp.json.return_value = {
                "result": [
                    {"SEC_CODE": "510300", "STAT_DATE": "2026-12-16", "TOT_VOL": "5000000"},
                    {"SEC_CODE": "510310", "STAT_DATE": "2026-12-16", "TOT_VOL": "3000000"},
                    {"SEC_CODE": "510330", "STAT_DATE": "2026-12-16", "TOT_VOL": "2500000"},
                ],
                "pageHelp": {"total": 3},
            }
            fake_sse_sess = mock.Mock()
            fake_sse_sess.get.return_value = bad_sse_resp
            with self.assertRaises(ValueError):
                synthesize_ready_rows(
                    snap, html, history_path=hist, auto_cap_path=auto,
                    session=fake_sse_sess,
                    index_fetcher=lambda s, a, b: [("2026-12-17", 3992.54)],
                    szse_fetcher=lambda a, b, session=None: {("2026-12-17", "159919"): 2.0e10},
                    nav_fetcher=lambda s, code, a, b, p: {"2026-12-17": 4.0},
                    sse_fetcher=fetch_shares_sse,
                )

    def test_compute_float_cap_rejects_negative_price_and_negative_shares(self):
        constituents = _make_constituents(300)
        quotes = {
            sym: _make_quote(code, f"S{i}", "10.00", "9.90", "1000", "20261228161400", "100.00", "1000000000")
            for i, (sym, code) in enumerate(constituents)
        }
        idx_q = _make_quote("000300", "沪深300", "3910.00", "3902.84", "10000", "20261228161409", "30000.00", "")
        after_close = datetime(2026, 12, 28, 15, 37, tzinfo=BJ)

        # 负收盘价必须拒绝，不得误作停牌
        q_neg_price = dict(quotes)
        sym0, code0 = constituents[0]
        q_neg_price[sym0] = _make_quote(code0, "S0", "-99.50", "10.00", "888", "CORRUPT", "100.00", "1000000000")
        with self.assertRaises(ValueError):
            compute_float_cap("2026-12-28", constituents, q_neg_price, idx_q, now=after_close)

        # 负流通股本必须拒绝，不得静默回退
        q_neg_shares = dict(quotes)
        q_neg_shares[sym0] = _make_quote(code0, "S0", "10.00", "9.90", "1000", "20261228161400", "100.00", "-500000000")
        with self.assertRaises(ValueError):
            compute_float_cap("2026-12-28", constituents, q_neg_shares, idx_q, now=after_close)



if __name__ == "__main__":
    unittest.main()
