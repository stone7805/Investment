import csv
import hashlib
import math
from pathlib import Path
import tempfile
import unittest

from risk_indicator.build import build, load_snapshot, quantile_linear

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT = ROOT / "risk_indicator" / "ratio_snapshot.csv"


class RiskIndicatorTests(unittest.TestCase):
    def test_snapshot_full_and_percentiles(self):
        data = load_snapshot(SNAPSHOT)
        self.assertEqual(data["start"], "2022-01-04")
        self.assertGreaterEqual(data["end"], "2026-12-16")
        self.assertGreaterEqual(data["count"], 1200)
        self.assertEqual(data["count"], len(data["rows"]))
        self.assertEqual(data["source_sha256"], hashlib.sha256(SNAPSHOT.read_bytes()).hexdigest())
        values = sorted(row["ratio_pct"] for row in data["rows"])
        self.assertTrue(0 < data["p10"] < data["p50"] < data["p90"])
        self.assertAlmostEqual(data["p10"], quantile_linear(values, .1), places=12)
        self.assertAlmostEqual(data["p50"], quantile_linear(values, .5), places=12)
        self.assertAlmostEqual(data["p90"], quantile_linear(values, .9), places=12)
        self.assertAlmostEqual(data["latest"], data["rows"][-1]["ratio_pct"], places=12)
        self.assertAlmostEqual(data["latest_rank_pct"],
                               100 * sum(x <= data["latest"] for x in values) / len(values), places=12)

    def test_reject_wrong_ratio_or_count(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "broken.csv"
            with SNAPSHOT.open(encoding="utf-8-sig", newline="") as f:
                reader = csv.DictReader(f)
                row = next(reader)
                columns = reader.fieldnames
            for col, replacement in (("ratio_pct", "50"), ("complete_fund_count", "3"),
                                     ("csi300_circulating_cap_yuan", "NaN")):
                changed = dict(row)
                changed[col] = replacement
                with source.open("w", encoding="utf-8", newline="") as f:
                    writer = csv.DictWriter(f, fieldnames=columns)
                    writer.writeheader()
                    writer.writerow(changed)
                with self.subTest(col=col), self.assertRaises(ValueError):
                    load_snapshot(source)

    def test_build_embeds_valid_data(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "risk.html"
            payload = build(SNAPSHOT, target)
            html = target.read_text(encoding="utf-8")
            self.assertIn('href="index.html"', html)
            self.assertIn('"p10":', html)
            self.assertIn('"p50":', html)
            self.assertIn('"p90":', html)
            self.assertIn(f'"count":{payload["count"]}', html)
            self.assertIn('name:\'P10\'', html)
            self.assertNotIn("/*__RISK_DATA__*/{}", html)
            self.assertGreater(payload["p90"], payload["p10"])


if __name__ == "__main__":
    unittest.main()
