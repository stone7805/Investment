import csv
from datetime import date
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest

from risk_indicator.weekly_update import read_market_csv, candidate_rows, prepare
from risk_indicator.build import load_snapshot

ROOT = Path(__file__).resolve().parents[1]
SNAP = ROOT / 'risk_indicator' / 'ratio_snapshot.csv'
TODAY = date(2026, 12, 22)


class WeeklyRiskTests(unittest.TestCase):
    def market_file(self, path, lines):
        path.write_text('date,total_mv,float_mv,free_float_mv\n'+''.join(lines), encoding='utf-8')

    def fixed_seed(self, folder):
        # 仅取最早1200条历史基线；正式快照每周追加后测试依然稳定。
        target = Path(folder) / 'seed.csv'
        with SNAP.open(encoding='utf-8-sig', newline='') as source:
            reader = csv.DictReader(source)
            rows = [next(reader) for _ in range(1200)]
            columns = reader.fieldnames
        self.assertEqual(rows[-1]['date'], '2026-12-16')
        with target.open('w', encoding='utf-8-sig', newline='') as out:
            writer = csv.DictWriter(out, fieldnames=columns)
            writer.writeheader()
            writer.writerows(rows)
        return target

    def etf(self, *args, **kwargs):
        return [{'date':'2026-12-17','csi300_close':3992.54,
                 'aum_510300_yuan':200_000_000_000,'aum_510310_yuan':100_000_000_000,
                 'aum_510330_yuan':100_000_000_000,'aum_159919_yuan':100_000_000_000,
                 'complete_fund_count':4,'total_aum_yuan':500_000_000_000}]

    def test_all_rows_parsed_only_circulating(self):
        with tempfile.TemporaryDirectory() as folder:
            f=Path(folder)/'market.csv'
            self.market_file(f,['20261216,60749831577511.36,48450770003200,21660012642223.33\n',
                                '20261217,62000000000000,49000000000000,24000000000000\n'])
            data=read_market_csv(f,today=TODAY)
            self.assertEqual(data['2026-12-17'],Decimal('49000000000000'))
            seed=self.fixed_seed(folder)
            result=candidate_rows(seed,data,self.etf,today=TODAY)
            self.assertEqual(result[1],1)
            self.assertEqual(result[0][-1]['ratio_pct'],str(Decimal('500000000000')/Decimal('49000000000000')*100))
            prepared=prepare(seed,f,assets_fetcher=self.etf,today=TODAY)
            self.assertEqual(prepared[2],1)
            self.assertEqual(prepared[3]['end'],'2026-12-17')
            self.assertEqual(load_snapshot(seed)['end'],'2026-12-16')

    def test_reject_invalid_and_incomplete(self):
        with tempfile.TemporaryDirectory() as folder:
            f=Path(folder)/'market.csv'
            seed=self.fixed_seed(folder)
            base='20261216,60749831577511.36,48450770003200,21660012642223.33\n'
            cases=[('duplicate',base+base),('wrong cap',base.replace('48450770003200','48000000000000')),
                   ('free float in wrong column',base.replace('48450770003200','100')),
                   ('zero',base+'20261217,600,0,200\n'),('extra',base+'20261217,600,500,200,extra\n'),
                   ('future',base+'20261222,600,500,200\n')]
            for name,lines in cases:
                with self.subTest(name=name):
                    self.market_file(f,[lines])
                    with self.assertRaises(ValueError):
                        prepare(seed,f,assets_fetcher=self.etf,today=TODAY)
            self.market_file(f,[base+'20261218,62000000000000,49000000000000,24000000000000\n'])
            with self.assertRaisesRegex(ValueError,'日期不一致'):
                prepare(seed,f,assets_fetcher=self.etf,today=TODAY)


if __name__ == '__main__':
    unittest.main()
