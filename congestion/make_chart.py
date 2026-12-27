#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""升级版命令行出图工具（兼容原 congestion_chart.py 用法，复用健壮抓取与缺口感知均线）。

支持：
  - --market ashares|szshares|cyshares（全A股/深市/创业板独立拥挤度）
  - --index 上证指数/深证成指/创业板指/沪深300/中证500/中证1000/上证50/科创50
  - --years / --start / --end / --ma / --warn / --offline / --no-csv
  - matplotlib 为可选依赖（GitHub Actions 仅构建交互网页，无需安装 matplotlib）。
"""
from __future__ import annotations

import argparse
import csv
from datetime import date, datetime
import logging
from pathlib import Path
import sys

try:
    from .build import gap_aware_ma, load_payload
    from .fetch import INDEX_META, MARKET_KEYS, MARKETS, ROOT, bj_today, run as fetch_run
except ImportError:
    from build import gap_aware_ma, load_payload
    from fetch import INDEX_META, MARKET_KEYS, MARKETS, ROOT, bj_today, run as fetch_run

LOG = logging.getLogger("congestion-chart")

NAME_TO_CODE = {meta["name"]: code for code, meta in INDEX_META.items()}


def resolve_index_code(arg: str | None, market: str) -> str:
    if not arg:
        return MARKETS[market]["benchmark_code"]
    a = arg.strip()
    if a in NAME_TO_CODE:
        return NAME_TO_CODE[a]
    if a.upper() in INDEX_META:
        return a.upper()
    raise ValueError(
        f"不支持的指数：{arg!r}。可选名称：{'、'.join(NAME_TO_CODE.keys())} 或代码：{'、'.join(INDEX_META.keys())}"
    )


def shift_years(d: date, years: float) -> date:
    whole = int(years)
    rem_days = int(round((years - whole) * 365.25))
    try:
        base = d.replace(year=d.year - whole)
    except ValueError:
        base = d.replace(year=d.year - whole, day=28)
    return date.fromordinal(base.toordinal() - rem_days)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="大盘拥挤度 × 指数 双轴静态图（升级健壮版）")
    parser.add_argument("-m", "--market", choices=list(MARKET_KEYS), default="ashares",
                        help="拥挤度口径：ashares(全A股) / szshares(深市) / cyshares(创业板)")
    parser.add_argument("-i", "--index", help="右轴对照指数名称或代码（默认跟随所选市场基准指数）")
    parser.add_argument("--years", type=float, help="近 N 年（如 3、5、2.5）")
    parser.add_argument("--start", help="起始日期 YYYY-MM-DD")
    parser.add_argument("--end", help="结束日期 YYYY-MM-DD")
    parser.add_argument("--ma", type=int, default=5, help="拥挤度均线窗口（默认 5，缺口处不跨日计算）")
    parser.add_argument("--warn", type=float, default=50.0, help="警戒线百分比（默认 50）")
    parser.add_argument("--snapshot", type=Path, default=ROOT / "snapshot.csv")
    parser.add_argument("--index-snapshot", type=Path, default=ROOT / "index_snapshot.csv")
    parser.add_argument("--offline", action="store_true", help="离线模式：直接使用本地快照，不联网抓取")
    parser.add_argument("-o", "--output", type=Path, help="输出 PNG 路径")
    parser.add_argument("--no-csv", action="store_true", help="不导出筛选区间 CSV")
    parser.add_argument("--show", action="store_true", help="保存后弹出交互窗口")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

    if args.years is not None and (args.start or args.end):
        raise SystemExit("--years 与 --start/--end 不能同时使用")

    index_code = resolve_index_code(args.index, args.market)
    if not args.offline:
        fetch_run(args.snapshot, args.index_snapshot)

    payload = load_payload(args.snapshot, args.index_snapshot)
    dates = payload["dates"]
    mdata = payload["markets"][args.market]
    idata = payload["indexes"][index_code]

    full_ma = gap_aware_ma(mdata["pct"], args.ma)
    today = bj_today()
    if args.years is not None:
        start_s = shift_years(date.fromisoformat(mdata["stats"]["end"]), args.years).isoformat()
        end_s = mdata["stats"]["end"]
    else:
        start_s = args.start or dates[0]
        end_s = args.end or today.isoformat()

    rows = []
    for d, raw, ma_v, t5, tot, cl in zip(
        dates, mdata["pct"], full_ma, mdata["top5_yi"], mdata["total_yi"], idata["closes"]
    ):
        if start_s <= d <= end_s:
            rows.append((d, raw, ma_v, t5, tot, cl))

    if len(rows) < 2:
        raise SystemExit(f"目标区间 {start_s} ~ {end_s} 数据点不足")

    out_png = args.output or Path(f"congestion_{args.market}_{index_code}_{rows[0][0]}_{rows[-1][0]}.png")
    if not args.no_csv:
        csv_path = out_png.with_suffix(".csv")
        with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(["date", "congestion_pct", f"ma{args.ma}_pct", "top5_yi", "total_yi", f"close_{index_code}"])
            for r in rows:
                w.writerow(["" if x is None else x for x in r])
        LOG.info("数据已导出：%s", csv_path)

    try:
        import matplotlib
        if not args.show:
            matplotlib.use("Agg")
        import matplotlib.dates as mdates
        import matplotlib.pyplot as plt
    except ImportError:
        LOG.error("未安装 matplotlib，请执行 pip install matplotlib 后重新运行本地出图。")
        return 1

    plt.rcParams["font.sans-serif"] = [
        "Microsoft YaHei", "SimHei", "PingFang SC", "WenQuanYi Micro Hei",
        "Noto Sans CJK SC", "DejaVu Sans",
    ]
    plt.rcParams["axes.unicode_minus"] = False

    xs = [datetime.strptime(r[0], "%Y-%m-%d") for r in rows]
    raw_y = [float("nan") if r[1] is None else r[1] for r in rows]
    ma_y = [float("nan") if r[2] is None else r[2] for r in rows]
    idx_y = [float("nan") if r[5] is None else r[5] for r in rows]

    fig, ax1 = plt.subplots(figsize=(15, 7), dpi=120)
    ax1.plot(xs, raw_y, color="#c4c4cc", lw=1.0, label=f"{mdata['short_name']}拥挤度(原始)")
    ax1.plot(xs, ma_y, color="#b82e3f", lw=1.9, label=f"{mdata['short_name']}拥挤度 {args.ma}日均线")
    ax1.axhline(args.warn, color="#d97706", ls="--", lw=1.4, label=f"警戒线 {args.warn:.0f}%")
    ax1.set_ylabel("拥挤度 (%)")
    ax1.grid(True, alpha=0.25)

    ax2 = ax1.twinx()
    ax2.plot(xs, idx_y, color="#242353", lw=1.3, label=idata["name"])
    ax2.set_ylabel(idata["name"])

    ax1.xaxis.set_major_locator(mdates.AutoDateLocator(minticks=5, maxticks=12))
    ax1.xaxis.set_major_formatter(mdates.ConciseDateFormatter(ax1.xaxis.get_major_locator()))
    l1, lb1 = ax1.get_legend_handles_labels()
    l2, lb2 = ax2.get_legend_handles_labels()
    ax1.legend(l1 + l2, lb1 + lb2, loc="upper left", fontsize=9, framealpha=0.9)
    ax1.set_title(
        f"{mdata['short_name']}拥挤度（{args.ma}日均线）× {idata['name']}   {rows[0][0]} ~ {rows[-1][0]}",
        fontsize=13,
    )
    fig.autofmt_xdate()
    fig.tight_layout()
    fig.savefig(out_png, bbox_inches="tight")
    LOG.info("图表已保存：%s", out_png)
    if args.show:
        plt.show()
    plt.close(fig)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
