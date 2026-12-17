#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每周导入用户从同花顺下载的沪深300市值CSV；自动校验并生成本机风险页，不擅自推送。"""
from __future__ import annotations

import argparse
import csv
from datetime import date, datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation
import io
import logging
from pathlib import Path
import re
import subprocess
import sys
import tempfile

try:
    from .build import FIELDS, build, load_snapshot
    from .fetch_etf import fetch_etf_assets
except ImportError:
    from build import FIELDS, build, load_snapshot
    from fetch_etf import fetch_etf_assets

ROOT = Path(__file__).resolve().parents[1]
SEED = ROOT / 'risk_indicator' / 'ratio_snapshot.csv'
PAGE = ROOT / 'docs' / 'risk.html'
LOG = logging.getLogger('weekly-risk')
BJ = timezone(timedelta(hours=8))
MARKET_COLS = ('date', 'total_mv', 'float_mv', 'free_float_mv')


def parse_date(raw: str, line: int, *, today: date | None = None) -> str:
    value = raw.strip()
    if re.fullmatch(r'\d{8}', value):
        value = f'{value[:4]}-{value[4:6]}-{value[6:]}'
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        raise ValueError(f'市值CSV第{line}行日期格式错误')
    try:
        day = datetime.strptime(value, '%Y-%m-%d').date()
    except ValueError:
        raise ValueError(f'市值CSV第{line}行日期不存在') from None
    if day.weekday() > 4 or day >= (today or datetime.now(BJ).date()):
        raise ValueError(f'市值CSV第{line}行日期为周末或未来日期')
    return value


def positive(raw: str, line: int, key: str) -> Decimal:
    try:
        x = Decimal(raw.strip())
    except (InvalidOperation, AttributeError):
        raise ValueError(f'市值CSV第{line}行 {key} 无法解析') from None
    if not x.is_finite() or x <= 0:
        raise ValueError(f'市值CSV第{line}行 {key} 不是有限正数')
    return x


def read_market_csv(source: Path, *, today: date | None = None) -> dict[str, Decimal]:
    """扫描全部原始行；字段、日期、量级关系任何异常均拒绝，绝不抽样或补缺。"""
    result: dict[str, Decimal] = {}
    with source.open('r', encoding='utf-8-sig', newline='') as fh:
        reader = csv.DictReader(fh)
        if tuple(reader.fieldnames or ()) != MARKET_COLS:
            raise ValueError('市值CSV表头须严格为 date,total_mv,float_mv,free_float_mv（单位人民币元）')
        for line, row in enumerate(reader, 2):
            if None in row or any(v is None or not v.strip() for v in row.values()):
                raise ValueError(f'市值CSV第{line}行有空值或多余字段')
            day = parse_date(row['date'], line, today=today)
            if day in result:
                raise ValueError(f'市值CSV第{line}行日期重复：{day}')
            total = positive(row['total_mv'], line, 'total_mv')
            circ = positive(row['float_mv'], line, 'float_mv')
            free = positive(row['free_float_mv'], line, 'free_float_mv')
            if not free <= circ <= total:
                raise ValueError(f'市值CSV第{line}行总/流通/自由流通市值关系异常')
            result[day] = circ
    if not result:
        raise ValueError('市值CSV为空')
    LOG.info('已检查用户下载CSV全部%d行；只取 float_mv（人民币元）', len(result))
    return result


def git(*args: str, timeout: int = 90) -> str:
    try:
        done = subprocess.run(['git', '-C', str(ROOT), *args], capture_output=True,
                              text=True, encoding='utf-8', errors='replace', timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        raise RuntimeError('Git命令不可用或超时；请查看本机网络/登录状态') from None
    if done.returncode:
        # Git响应可能含本机账户信息；不把原始错误写进日志。
        raise RuntimeError(f'Git操作未成功：{args[0]}；已保留现有文件，请检查登录和网络')
    return done.stdout.strip()


def check_repository(*, verify_remote: bool = False, allow_modified: bool = False) -> None:
    if git('branch', '--show-current') != 'main':
        raise RuntimeError('请在Investment仓库的main分支运行，未改动任何文件')
    targets = ['risk_indicator/ratio_snapshot.csv', 'docs/risk.html']
    if not allow_modified and git('status', '--porcelain=v1', '--', *targets):
        raise RuntimeError('风险页面或历史快照有未提交更改；请先处理，脚本不会覆盖')
    if verify_remote:
        local = git('rev-parse', 'HEAD')
        remote_text = git('ls-remote', '--heads', 'origin', 'main')
        if not remote_text or remote_text.split()[0] != local:
            raise RuntimeError('本机版本与GitHub main不一致；请先同步，不会覆盖未提交工作')


def candidate_rows(snapshot: Path, market: dict[str, Decimal], assets_fetcher=fetch_etf_assets,
                   *, today: date | None = None):
    before = load_snapshot(snapshot)
    with snapshot.open('r', encoding='utf-8-sig', newline='') as fh:
        original = list(csv.DictReader(fh))
    last = before['end']
    if last not in market:
        raise ValueError(f'导出市值CSV请包含上一有效日 {last}，用于核对衔接；本次不更新')
    old_cap = Decimal(original[-1]['csi300_circulating_cap_yuan'])
    if abs(market[last] - old_cap) > Decimal('0.01'):
        raise ValueError(f'上一有效日 {last} 的流通市值与历史表不一致，拒绝自动拼接')
    # 若导出包含历史日期，逐日与已保存分母比对，不静默改写历史。
    known = {r['date']: Decimal(r['csi300_circulating_cap_yuan']) for r in original}
    for day, circ in market.items():
        if day in known and abs(circ - known[day]) > Decimal('0.01'):
            raise ValueError(f'{day} 历史流通市值与原数据不同，需人工核对修订')
    new_dates = sorted(d for d in market if d > last)
    if not new_dates:
        LOG.info('没有新的市值日期；未修改网页和历史表')
        return None
    if len(new_dates) > 15 or (datetime.strptime(new_dates[-1], '%Y-%m-%d') -
                               datetime.strptime(last, '%Y-%m-%d')).days > 25:
        raise ValueError('一次新增超过15个交易日或间隔超过25天，请按周补齐并核查缺口')
    if new_dates[-1] >= (today or datetime.now(BJ).date()).isoformat():
        raise ValueError('只接受截至昨天的完整交易日，不发布当日盘中数据')
    start = (datetime.strptime(last, '%Y-%m-%d') + timedelta(days=1)).strftime('%Y-%m-%d')
    fetched = assets_fetcher(start, new_dates[-1])
    dates = [r['date'] for r in fetched]
    if dates != new_dates:
        raise ValueError('同花顺市值日期与指数/四只ETF完整日期不一致：有缺日或错日，不发布')
    added = []
    for row in fetched:
        day = row['date']
        cap = market[day]
        ratio = Decimal(str(row['total_aum_yuan'])) / cap * 100
        added.append({**row, 'csi300_circulating_cap_yuan': str(cap), 'ratio_pct': str(ratio)})
    return original + added, len(added)


def prepare(snapshot: Path, market_csv: Path, *, assets_fetcher=fetch_etf_assets,
            today: date | None = None):
    market = read_market_csv(market_csv, today=today)
    result = candidate_rows(snapshot, market, assets_fetcher, today=today)
    if result is None:
        return None
    rows, added = result
    output = io.StringIO(newline='')
    writer = csv.DictWriter(output, fieldnames=list(FIELDS), lineterminator='\n')
    writer.writeheader()
    writer.writerows(rows)
    with tempfile.TemporaryDirectory(prefix='risk-weekly-', dir=ROOT / 'risk_indicator') as tmp:
        temp = Path(tmp)
        csv_path = temp / 'ratio_snapshot.csv'
        html_path = temp / 'risk.html'
        csv_path.write_text(output.getvalue(), encoding='utf-8-sig')
        payload = build(csv_path, html_path)
        if payload['count'] != len(rows) or payload['end'] != rows[-1]['date']:
            raise ValueError('输出回读日期/条数校验失败，不上传')
        return csv_path.read_bytes(), html_path.read_bytes(), added, payload


def commit_and_upload(last_day: str) -> None:
    """仅提交本轮两个成品，推送前复核远端，失败保留本机文件。"""
    local = git('rev-parse', 'HEAD')
    if git('ls-remote', '--heads', 'origin', 'main').split()[0] != local:
        raise RuntimeError('提交前远端main已变化，停止上传并保留本机产物')
    try:
        name, email = git('config', '--get', 'user.name'), git('config', '--get', 'user.email')
    except RuntimeError:
        raise RuntimeError('本仓库未设置提交署名；本机文件已保留，请联系助手协助发布') from None
    if not name or not email:
        raise RuntimeError('本仓库未设置提交署名；本机文件已保留，请联系助手协助发布')
    selected = ['risk_indicator/ratio_snapshot.csv', 'docs/risk.html']
    git('add', '--', *selected)
    git('diff', '--cached', '--check', '--', *selected)
    git('commit', '--only', '-m', f'Update ETF risk indicator through {last_day}', '--', *selected)
    git('push', 'origin', 'main', timeout=180)
    if git('ls-remote', '--heads', 'origin', 'main').split()[0] != git('rev-parse', 'HEAD'):
        raise RuntimeError('远端状态未确认；本机产物已保留，不能声称已上传')


def run(market_csv: Path, *, publish: bool = True, upload: bool = False,
        assets_fetcher=fetch_etf_assets) -> str:
    check_repository(verify_remote=upload, allow_modified=not publish)
    if upload and not publish:
        raise ValueError('--check-only 不能与 --upload 同时使用')
    if upload:
        # 上传前要求当前本机Git署名已配置，不在脚本内修改Git配置。
        try:
            name, email = git('config', '--get', 'user.name'), git('config', '--get', 'user.email')
        except RuntimeError:
            raise RuntimeError('仓库未配置Git署名；先用 --check-only 预演，或请助手协助发布') from None
        if not name or not email:
            raise RuntimeError('仓库未配置Git署名；先用 --check-only 预演，或请助手协助发布')
    result = prepare(SEED, market_csv, assets_fetcher=assets_fetcher)
    if result is None:
        return 'unchanged'
    csv_body, html_body, added, payload = result
    if not publish:
        LOG.info('预演通过：新增%d日，截至%s；未修改仓库或网站', added, payload['end'])
        return 'dry-run'
    # 所有数据和页面先在临时文件中生成并回读通过；同目录的成品分别原子替换。
    csv_pending = SEED.with_name('ratio_snapshot.pending.csv')
    html_pending = PAGE.with_name('risk.pending.html')
    if csv_pending.exists() or html_pending.exists():
        raise RuntimeError('发现上次未完成的待发布文件，请先检查；脚本不会覆盖')
    csv_pending.write_bytes(csv_body)
    html_pending.write_bytes(html_body)
    csv_pending.replace(SEED)
    html_pending.replace(PAGE)
    if not upload:
        LOG.info('已更新本机文件：新增%d日、截至%s；未提交/推送。请审阅后另行部署。', added, payload['end'])
        return 'prepared'
    commit_and_upload(payload['end'])
    LOG.info('推送已完成：截至%s；线上仍以Actions成功并读回页面为准', payload['end'])
    return 'pushed_unverified'


def main() -> int:
    parser = argparse.ArgumentParser(description='导入同花顺沪深300市值CSV，同日采集四只ETF并生成本机风险页')
    parser.add_argument('market_csv', type=Path, help='包含上一有效日和新增日的CSV：date,total_mv,float_mv,free_float_mv，单位元')
    parser.add_argument('--check-only', action='store_true', help='仅检查并模拟绘图，不写仓库、不提交或推送')
    parser.add_argument('--upload', action='store_true', help='校验后自动提交并推送仅两个风险文件；需本机Git身份和登录态')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s',
                        handlers=[logging.StreamHandler(sys.stdout), logging.FileHandler(ROOT / 'risk_indicator' / 'run.log', encoding='utf-8')])
    try:
        result = run(args.market_csv, publish=not args.check_only, upload=args.upload)
        LOG.info('结果：%s', result)
        return 0
    except Exception as exc:
        LOG.error('更新未完成：%s', exc)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
