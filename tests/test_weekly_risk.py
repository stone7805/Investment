import csv
import io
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
        market=Path(folder)/'history.csv'
        with market.open('w',encoding='utf-8-sig',newline='') as f:
            w=csv.DictWriter(f,fieldnames=['date','total_mv','float_mv','free_float_mv']);w.writeheader()
            for r in rows:
                cap=Decimal(r['csi300_circulating_cap_yuan'])
                w.writerow({'date':r['date'],'total_mv':str(cap*Decimal('1.25')),
                            'float_mv':str(cap),'free_float_mv':str(cap*Decimal('.45'))})
        # 末行的三列应与用户已提供的原始历史一致。
        with market.open(encoding='utf-8-sig',newline='') as f:
            records=list(csv.DictReader(f))
        records[-1].update(total_mv='60749831577511.36',float_mv='48450770003200',free_float_mv='21660012642223.332')
        # 夹具固定初始1200日，生产文件被每周增量更新后也不能改变测试口径。
        rows[-1]['csi300_circulating_cap_yuan']='48450770003200.0'
        rows[-1]['ratio_pct']=str(Decimal(rows[-1]['total_aum_yuan'])/Decimal('48450770003200')*100)
        with target.open('w', encoding='utf-8-sig', newline='') as out:
            writer = csv.DictWriter(out, fieldnames=columns)
            writer.writeheader()
            writer.writerows(rows)
        with market.open('w',encoding='utf-8-sig',newline='') as f:
            w=csv.DictWriter(f,fieldnames=['date','total_mv','float_mv','free_float_mv']);w.writeheader();w.writerows(records)
        return target,market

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
            self.assertEqual(data['2026-12-17']['float_mv'],Decimal('49000000000000'))
            seed,history=self.fixed_seed(folder)
            result=candidate_rows(seed,data,self.etf,today=TODAY,history_path=history)
            self.assertEqual(result[2],1)
            self.assertEqual(result[0][-1]['ratio_pct'],str(Decimal('500000000000')/Decimal('49000000000000')*100))
            prepared=prepare(seed,f,assets_fetcher=self.etf,today=TODAY,history_path=history)
            self.assertEqual(prepared[3],1)
            self.assertEqual(prepared[5]['end'],'2026-12-17')
            self.assertEqual(load_snapshot(seed)['end'],'2026-12-16')

    def test_threshold_all_three_columns_and_confirmed_revision(self):
        with tempfile.TemporaryDirectory() as folder:
            f=Path(folder)/'market.csv'
            seed,history=self.fixed_seed(folder)
            self.market_file(f,[
                '20261216,60991647023168.23,48674331105810,21784182193306.273\n',
                '20261217,62000000000000,49000000000000,24000000000000\n'])
            with self.assertRaisesRegex(ValueError,'超过0.1%'):
                prepare(seed,f,assets_fetcher=self.etf,today=TODAY,history_path=history)
            result=prepare(seed,f,assets_fetcher=self.etf,today=TODAY,history_path=history,
                           confirmed_dates=frozenset({'2026-12-16'}))
            self.assertEqual(result[3],1)
            self.assertEqual(result[4],('2026-12-16',))
            self.assertEqual(result[5]['end'],'2026-12-17')
            with io.TextIOWrapper(io.BytesIO(result[0]),encoding='utf-8-sig',newline='') as stream:
                saved=list(csv.DictReader(stream))
            self.assertEqual(saved[-2]['csi300_circulating_cap_yuan'],'48674331105810')
            self.assertEqual(saved[-1]['csi300_circulating_cap_yuan'],'49000000000000')
            with io.TextIOWrapper(io.BytesIO(result[2]),encoding='utf-8-sig',newline='') as stream:
                revised=list(csv.DictReader(stream))[-2]
            self.assertEqual(revised['float_mv'],'48674331105810')

    def test_reject_invalid_and_incomplete(self):
        with tempfile.TemporaryDirectory() as folder:
            f=Path(folder)/'market.csv'
            seed,history=self.fixed_seed(folder)
            base='20261216,60749831577511.36,48450770003200,21660012642223.33\n'
            cases=[('duplicate',base+base),('wrong cap',base.replace('48450770003200','48000000000000')),
                   ('free float in wrong column',base.replace('48450770003200','100')),
                   ('zero',base+'20261217,600,0,200\n'),('extra',base+'20261217,600,500,200,extra\n'),
                   ('future',base+'20261223,600,500,200\n')]
            for name,lines in cases:
                with self.subTest(name=name):
                    self.market_file(f,[lines])
                    with self.assertRaises(ValueError):
                        prepare(seed,f,assets_fetcher=self.etf,today=TODAY,history_path=history)
            self.market_file(f,[base+'20261218,62000000000000,49000000000000,24000000000000\n'])
            with self.assertRaisesRegex(ValueError,'日期不一致'):
                prepare(seed,f,assets_fetcher=self.etf,today=TODAY,history_path=history)

    def test_pending_files_cleaned_on_publish_failure(self):
        from unittest import mock
        import risk_indicator.weekly_update as wu

        with tempfile.TemporaryDirectory() as folder:
            d = Path(folder)
            seed, history = self.fixed_seed(folder)
            page = d / 'risk.html'
            page.write_text('old-html', encoding='utf-8')
            market_csv = d / 'market.csv'
            self.market_file(market_csv, [
                '20261216,60749831577511.36,48450770003200,21660012642223.33\n',
                '20261217,62000000000000,49000000000000,24000000000000\n',
            ])
            orig_replace = Path.replace
            calls = {'n': 0}

            def flaky_replace(self_p, target):
                calls['n'] += 1
                if calls['n'] == 2:
                    raise OSError('simulated replace crash')
                return orig_replace(self_p, target)

            with mock.patch.object(wu, 'SEED', seed), \
                 mock.patch.object(wu, 'MARKET_HISTORY', history), \
                 mock.patch.object(wu, 'PAGE', page), \
                 mock.patch.object(wu, 'check_repository'), \
                 mock.patch.object(wu, 'prepare', return_value=(b'csv', b'html', b'mkt', 1, (), {'end': '2026-12-17'})), \
                 mock.patch.object(Path, 'replace', flaky_replace):
                with self.assertRaises(OSError):
                    wu.run(market_csv, publish=True, upload=False)
            # 异常后不得遗留 .pending 文件锁死后续重跑
            leftovers = list(d.glob('*.pending.*'))
            self.assertEqual(leftovers, [])


if __name__ == '__main__':
    unittest.main()
