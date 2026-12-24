#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""matplotlib 全区间双轴图两张：恐慌（连跌）与贪心（连涨）。
左轴上证指数（历史 sh 为空时留提示、断线不补零），右轴恰3/4/5天占比与≥3天合计虚线。
先 savefig 到 /mnt/data/result/ 再 show；固定 CJK 字体。
用法：python sentiment/make_charts.py [--csv sentiment/snapshot.csv] [--outdir /mnt/data/result]
"""
from __future__ import annotations

import argparse
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib import font_manager
import pandas as pd


def setup_cjk_font():
    for name in ("Microsoft YaHei", "SimHei", "WenQuanYi Micro Hei",
                 "WenQuanYi Zen Hei", "Noto Sans CJK SC"):
        try:
            font_manager.findfont(name, fallback_to_default=False)
            plt.rcParams["font.family"] = name
            break
        except Exception:
            continue
    plt.rcParams["axes.unicode_minus"] = False


def draw(df: pd.DataFrame, side: str, outpath: Path):
    """side: 'dn' 恐慌 / 'up' 贪心"""
    label = "连跌" if side == "dn" else "连涨"
    title = "恐慌" if side == "dn" else "贪心"
    colors = ["#175e9f", "#cf6245", "#267a55"]
    fig, ax1 = plt.subplots(figsize=(15, 7), dpi=130)
    x = pd.to_datetime(df["date"])
    total = df["total"].astype(float)
    sh = pd.to_numeric(df["sh"], errors="coerce")
    has_sh = sh.notna().any()
    if has_sh:
        ax1.plot(x, sh, color="#101014", lw=1.4, label="上证指数（左轴，点）", zorder=1)
    else:
        ax1.text(0.5, 0.5, "上证指数历史数据待 CI 首次运行自动回填\n（sh 列为空，指数线暂缺）",
                 transform=ax1.transAxes, ha="center", va="center",
                 fontsize=14, color="#888",
                 bbox=dict(boxstyle="round", fc="#f6f6f3", ec="#dedee2"))
    ax1.set_ylabel("上证指数（点）")
    ax1.set_xlabel("日期")
    ax2 = ax1.twinx()
    for i, n in enumerate((3, 4, 5)):
        pct = df[f"{side}{n}"].astype(float) / total * 100
        ax2.plot(x, pct, color=colors[i], lw=1.0, alpha=.85,
                 label=f"{label}恰{n}天占比（%）", zorder=2)
    sumpct = df[f"{side}3p"].astype(float)
    ax2.plot(x, sumpct, color="#242353", lw=1.8, ls="--",
             label=f"{label}≥3天合计占比（%，含6天以上尾部）", zorder=3)
    p90 = sumpct.quantile(.9, interpolation="linear")
    ax2.axhline(p90, color="#a9435f", ls=":", lw=1.2,
                label=f"合计 P90 = {p90:.2f}%")
    imax = int(sumpct.idxmax())
    ax2.scatter([x.iloc[imax]], [sumpct.iloc[imax]], marker="D", s=60,
                color="#a9435f", zorder=4)
    ax2.annotate(f"最大 {sumpct.iloc[imax]:.2f}%\n{df['date'].iloc[imax]}",
                 (x.iloc[imax], sumpct.iloc[imax]),
                 textcoords="offset points", xytext=(8, 8), fontsize=9, color="#a9435f")
    ax2.set_ylabel("占当日A股总数比例（%）")
    h1, l1 = ax1.get_legend_handles_labels()
    h2, l2 = ax2.get_legend_handles_labels()
    ax1.legend(h1 + h2, l1 + l2, loc="upper left", fontsize=9, ncol=2, framealpha=.9)
    span = f"{df['date'].iloc[0]} ~ {df['date'].iloc[-1]}"
    ax1.set_title(f"{title}指标：{label}天数分档占比 vs 上证指数（{span}，{len(df)}个交易日）",
                  fontsize=14)
    note = "口径：“≥3天合计”包含6天以上尾部，恒≥恰3/4/5天之和；历史来自同花顺手工导出，此后快照自动抓取。"
    if not has_sh:
        note += " 左轴指数缺失，待回填。"
    fig.text(0.01, 0.01, note, fontsize=8, color="#666")
    fig.tight_layout(rect=(0, 0.03, 1, 1))
    fig.savefig(outpath, bbox_inches="tight")
    plt.show()
    plt.close(fig)
    print(f"已保存 {outpath}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--csv", type=Path,
                        default=Path(__file__).resolve().parent / "snapshot.csv")
    parser.add_argument("--outdir", type=Path, default=Path("/mnt/data/result"))
    args = parser.parse_args()
    setup_cjk_font()
    df = pd.read_csv(args.csv, encoding="utf-8-sig")
    args.outdir.mkdir(parents=True, exist_ok=True)
    draw(df, "dn", args.outdir / "图1_恐慌_2024-2026.png")
    draw(df, "up", args.outdir / "图2_贪心_2024-2026.png")


if __name__ == "__main__":
    main()