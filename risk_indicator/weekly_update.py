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
MARKET_HISTORY = ROOT / 'risk_indicator' / 'market_cap_history.csv'
AUTO_CAP = ROOT / 'risk_indicator' / 'auto_float_cap.csv'
PAGE = ROOT / 'docs' / 'risk.html'
LOG = logging.getLogger('weekly-risk')
BJ = timezone(timedelta(hours=8))
MARKET_COLS = ('date', 'total_mv', 'float_mv', 'free_float_mv')
AUTO_CAP_COLS = ('date', 'float_mv', 'constituent_count', 'cons_date', 'index_float_mv_yi', 'source')


def _read_auto_float_caps(path: Path) -> dict[str, Decimal]:
    if not path.exists():
        return {}
    result: dict[str, Decimal] = {}
    with path.open('r', encoding='utf-8-sig', newline='') as fh:
        reader = csv.DictReader(fh)
        if tuple(reader.fieldnames or ()) != AUTO_CAP_COLS:
            raise ValueError('auto_float_cap.csv 表头结构不符')
        for line, row in enumerate(reader, 2):
            if None in row or any(v is None or not v.strip() for v in row.values()):
                raise ValueError(f'auto_float_cap.csv 第{line}行存在空值或多余字段')
            day = row['date'].strip()
            if day in result:
                raise ValueError(f'auto_float_cap.csv 第{line}行日期重复：{day}')
            result[day] = positive(row['float_mv'], line, 'float_mv')
    return result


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
    if day.weekday() > 4 or day > (today or datetime.now(BJ).date()):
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


def read_market_csv(source: Path, *, today: date | None = None) -> dict[str, dict[str, Decimal]]:
    """扫描全部原始行；字段、日期、量级关系任何异常均拒绝，绝不抽样或补缺。"""
    result: dict[str, dict[str, Decimal]] = {}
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
            result[day] = {'total_mv': total, 'float_mv': circ, 'free_float_mv': free}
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
    targets = ['risk_indicator/ratio_snapshot.csv', 'risk_indicator/market_cap_history.csv', 'docs/risk.html']
    if not allow_modified and git('status', '--porcelain=v1', '--', *targets):
        raise RuntimeError('风险页面或历史快照有未提交更改；请先处理，脚本不会覆盖')
    if verify_remote:
        local = git('rev-parse', 'HEAD')
        remote_text = git('ls-remote', '--heads', 'origin', 'main')
        if not remote_text or remote_text.split()[0] != local:
            raise RuntimeError('本机版本与GitHub main不一致；请先同步，不会覆盖未提交工作')


def candidate_rows(snapshot: Path, market: dict[str, dict[str, Decimal]], assets_fetcher=fetch_etf_assets,
                   *, today: date | None = None, history_path: Path = MARKET_HISTORY,
                   confirmed_dates: frozenset[str] = frozenset(),
                   auto_cap_path: Path | None = None):
    before = load_snapshot(snapshot)
    with snapshot.open('r', encoding='utf-8-sig', newline='') as fh:
        original = list(csv.DictReader(fh))
    last = before['end']
    snap_by_date = {r['date']: r for r in original}
    snap_dates = set(snap_by_date)
    with history_path.open('r', encoding='utf-8-sig', newline='') as fh:
        source_reader = csv.DictReader(fh)
        if tuple(source_reader.fieldnames or ()) != MARKET_COLS:
            raise ValueError('历史三列市值表结构不符')
        prior = {r['date']: {c: positive(r[c], i, c) for c in MARKET_COLS[1:]}
                 for i, r in enumerate(source_reader, 2)}
    if not set(prior) <= snap_dates:
        raise ValueError('历史三列市值表与网站交易日不一致')
    auto_dates = snap_dates - set(prior)
    resolved_auto_cap = (
        auto_cap_path if auto_cap_path is not None
        else (AUTO_CAP if history_path == MARKET_HISTORY else None)
    )
    if auto_dates:
        if resolved_auto_cap is None or not resolved_auto_cap.exists():
            raise ValueError('历史三列市值表与网站交易日不一致')
        auto_caps = _read_auto_float_caps(resolved_auto_cap)
        for day in sorted(auto_dates):
            if day not in auto_caps:
                raise ValueError(f'自动日更日期 {day} 缺少 auto_float_cap.csv 记录')
            if auto_caps[day] != Decimal(snap_by_date[day]['csi300_circulating_cap_yuan']):
                raise ValueError(f'自动日更日期 {day} 流通市值与快照不一致')
    if any(prior[r['date']]['float_mv'] != Decimal(r['csi300_circulating_cap_yuan'])
           for r in original if r['date'] in prior):
        raise ValueError('历史流通市值表与网站分母不一致')
    last_prior = max(prior)
    if last not in market and last_prior not in market:
        raise ValueError(f'导出市值CSV请包含上一有效日 {last}（或同花顺历史末日 {last_prior}），用于核对衔接；本次不更新')
    revised: dict[str, dict[str, Decimal]] = {}
    calibrated: dict[str, dict[str, Decimal]] = {}
    threshold = Decimal('0.001')  # 相对差0.1%；各日期各字段独立检查
    for day, values in market.items():
        if day in prior:
            ratios = {key: abs(values[key] - prior[day][key]) / prior[day][key]
                      for key in MARKET_COLS[1:]}
            flagged = {key: ratio for key, ratio in ratios.items() if ratio > threshold}
            if flagged and day not in confirmed_dates:
                shown = ', '.join(f'{key}={ratio * 100:.4f}%' for key, ratio in flagged.items())
                raise ValueError(f'{day} 历史三列市值差异超过0.1%：{shown}；先人工核实再更新')
            if flagged:
                revised[day] = values  # 用户核实后，三列同一版本替换并重算占比
            elif any(values[key] != prior[day][key] for key in MARKET_COLS[1:]):
                LOG.info('%s 历史三列市值差异均不超过0.1%%，沿用旧数据', day)
        elif day in auto_dates:
            auto_mv = Decimal(snap_by_date[day]['csi300_circulating_cap_yuan'])
            ratio = abs(values['float_mv'] - auto_mv) / auto_mv
            if ratio > threshold and day not in confirmed_dates:
                raise ValueError(f'{day} 自动分母与同花顺 float_mv 差异超过0.1%：{ratio * 100:.4f}%；先人工核实再更新')
            calibrated[day] = values
            LOG.info('%s 自动日更日期已由同花顺 float_mv 校准（相对差=%.4f%%）', day, ratio * 100)
    new_dates = sorted(d for d in market if d > last)
    if auto_dates and new_dates:
        missing_auto = [d for d in sorted(auto_dates) if d not in market]
        if missing_auto:
            raise ValueError(f'导出市值CSV须覆盖待校准的自动日更日期 {missing_auto}，避免断档')
    if not new_dates and not revised and not calibrated:
        LOG.info('没有新的市值日期、待校准自动日或经确认的历史修订；未修改网页和历史表')
        return None
    cutoff = (today or datetime.now(BJ).date()).isoformat()
    if cutoff in new_dates:
        LOG.info('%s 为今天，只核验原始市值，不发布盘中记录', cutoff)
    publish_dates = [d for d in new_dates if d < cutoff]
    if len(publish_dates) > 15 or (publish_dates and
        (datetime.strptime(publish_dates[-1], '%Y-%m-%d') - datetime.strptime(last, '%Y-%m-%d')).days > 25):
        raise ValueError('一次新增超过15个交易日或间隔超过25天，请按周补齐并核查缺口')
    fetched = []
    if publish_dates:
        start = (datetime.strptime(last, '%Y-%m-%d') + timedelta(days=1)).strftime('%Y-%m-%d')
        fetched = assets_fetcher(start, publish_dates[-1])
        dates = [r['date'] for r in fetched]
        if dates != publish_dates:
            raise ValueError('同花顺市值日期与指数/四只ETF完整日期不一致：有缺日或错日，不发布')
    for row in original:
        day = row['date']
        if day in revised:
            cap = revised[day]['float_mv']
            row['csi300_circulating_cap_yuan'] = str(cap)
            row['ratio_pct'] = str(Decimal(row['total_aum_yuan']) / cap * 100)
        elif day in calibrated:
            cap = calibrated[day]['float_mv']
            row['csi300_circulating_cap_yuan'] = str(cap)
            row['ratio_pct'] = str(Decimal(row['total_aum_yuan']) / cap * 100)
    added = []
    for row in fetched:
        day = row['date']
        cap = market[day]['float_mv']
        ratio = Decimal(str(row['total_aum_yuan'])) / cap * 100
        added.append({**row, 'csi300_circulating_cap_yuan': str(cap), 'ratio_pct': str(ratio)})
    combined_market = {**prior, **revised, **calibrated, **{d: market[d] for d in publish_dates}}
    return original + added, combined_market, len(added), tuple(sorted(set(revised) | set(calibrated)))


def prepare(snapshot: Path, market_csv: Path, *, assets_fetcher=fetch_etf_assets,
            today: date | None = None, history_path: Path = MARKET_HISTORY,
            confirmed_dates: frozenset[str] = frozenset(),
            auto_cap_path: Path | None = None):
    market = read_market_csv(market_csv, today=today)
    result = candidate_rows(snapshot, market, assets_fetcher, today=today,
                            history_path=history_path, confirmed_dates=confirmed_dates,
                            auto_cap_path=auto_cap_path)
    if result is None:
        return None
    rows, combined_market, added, revised_dates = result
    output = io.StringIO(newline='')
    writer = csv.DictWriter(output, fieldnames=list(FIELDS), lineterminator='\n')
    writer.writeheader()
    writer.writerows(rows)
    with tempfile.TemporaryDirectory(prefix='risk-weekly-', dir=ROOT / 'risk_indicator') as tmp:
        temp = Path(tmp)
        csv_path = temp / 'ratio_snapshot.csv'
        html_path = temp / 'risk.html'
        market_path = temp / 'market_cap_history.csv'
        csv_path.write_text(output.getvalue(), encoding='utf-8-sig')
        with market_path.open('w', encoding='utf-8-sig', newline='') as fh:
            writer_market = csv.DictWriter(fh, fieldnames=list(MARKET_COLS), lineterminator='\n')
            writer_market.writeheader()
            for day in sorted(combined_market):
                writer_market.writerow({'date': day, **{key: str(combined_market[day][key]) for key in MARKET_COLS[1:]}})
        payload = build(csv_path, html_path)
        if payload['count'] != len(rows) or payload['end'] != rows[-1]['date']:
            raise ValueError('输出回读日期/条数校验失败，不上传')
        with market_path.open('r', encoding='utf-8-sig', newline='') as fh:
            checked = list(csv.DictReader(fh))
        checked_dates = {r['date'] for r in checked}
        row_dates = {r['date'] for r in rows}
        if checked_dates != set(combined_market) or not checked_dates <= row_dates:
            raise ValueError('三列市值历史表回读不一致')
        if not (row_dates - checked_dates) and (len(checked) != len(rows) or checked[-1]['date'] != payload['end']):
            raise ValueError('三列市值历史表回读不一致')
        return csv_path.read_bytes(), html_path.read_bytes(), market_path.read_bytes(), added, revised_dates, payload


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
    selected = ['risk_indicator/ratio_snapshot.csv', 'risk_indicator/market_cap_history.csv', 'docs/risk.html']
    git('add', '--', *selected)
    git('diff', '--cached', '--check', '--', *selected)
    git('commit', '--only', '-m', f'Update ETF risk indicator through {last_day}', '--', *selected)
    git('push', 'origin', 'main', timeout=180)
    if git('ls-remote', '--heads', 'origin', 'main').split()[0] != git('rev-parse', 'HEAD'):
        raise RuntimeError('远端状态未确认；本机产物已保留，不能声称已上传')


def run(market_csv: Path, *, publish: bool = True, upload: bool = False,
        assets_fetcher=fetch_etf_assets,
        confirmed_dates: frozenset[str] = frozenset()) -> str:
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
    result = prepare(SEED, market_csv, assets_fetcher=assets_fetcher,
                     confirmed_dates=confirmed_dates)
    if result is None:
        return 'unchanged'
    csv_body, html_body, market_body, added, revised_dates, payload = result
    if not publish:
        LOG.info('预演通过：新增%d日，修订历史日期%s，截至%s；未修改仓库或网站',
                 added, list(revised_dates), payload['end'])
        return 'dry-run'
    # 所有数据和页面先在临时文件中生成并回读通过；同目录的成品分别原子替换。
    csv_pending = SEED.with_name('ratio_snapshot.pending.csv')
    market_pending = MARKET_HISTORY.with_name('market_cap_history.pending.csv')
    html_pending = PAGE.with_name('risk.pending.html')
    if csv_pending.exists() or market_pending.exists() or html_pending.exists():
        raise RuntimeError('发现上次未完成的待发布文件，请先检查；脚本不会覆盖')
    try:
        csv_pending.write_bytes(csv_body)
        market_pending.write_bytes(market_body)
        html_pending.write_bytes(html_body)
        csv_pending.replace(SEED)
        market_pending.replace(MARKET_HISTORY)
        html_pending.replace(PAGE)
    finally:
        for pending in (csv_pending, market_pending, html_pending):
            if pending.exists():
                pending.unlink()
    if not upload:
        LOG.info('已更新本机文件：新增%d日，修订%s，截至%s；未提交/推送。',
                 added, list(revised_dates), payload['end'])
        return 'prepared'
    commit_and_upload(payload['end'])
    LOG.info('推送已完成：截至%s；线上仍以Actions成功并读回页面为准', payload['end'])
    return 'pushed_unverified'


def main() -> int:
    parser = argparse.ArgumentParser(description='导入同花顺沪深300市值CSV，同日采集四只ETF并生成本机风险页')
    parser.add_argument('market_csv', type=Path, help='包含上一有效日和新增日的CSV：date,total_mv,float_mv,free_float_mv，单位元')
    parser.add_argument('--check-only', action='store_true', help='仅检查并模拟绘图，不写仓库、不提交或推送')
    parser.add_argument('--upload', action='store_true', help='校验后提交并推送仅三份风险文件；需本机Git身份和登录态')
    parser.add_argument('--confirm-revision-date', action='append', default=[],
                        help='你已人工核实且超过0.1%%的历史修订日期，YYYY-MM-DD；可重复使用')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s',
                        handlers=[logging.StreamHandler(sys.stdout), logging.FileHandler(ROOT / 'risk_indicator' / 'run.log', encoding='utf-8')])
    try:
        confirmed = frozenset(args.confirm_revision_date)
        if any(not re.fullmatch(r'\d{4}-\d{2}-\d{2}', d) for d in confirmed):
            raise ValueError('--confirm-revision-date必须为YYYY-MM-DD')
        result = run(args.market_csv, publish=not args.check_only, upload=args.upload,
                     confirmed_dates=confirmed)
        LOG.info('结果：%s', result)
        return 0
    except Exception:
        LOG.exception('更新未完成')
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
