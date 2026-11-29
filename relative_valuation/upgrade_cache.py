#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""仅本地：从已校验的 schema 2 缓存与国债 CSV 构建含 ERP 的 schema 3 快照。"""
from __future__ import annotations

import argparse
import json
import os
import tempfile
from pathlib import Path

import pandas as pd

try:
    from .core import with_erp
    from .fetch import YIELD_SEED_SOURCE
except ImportError:
    from core import with_erp
    from fetch import YIELD_SEED_SOURCE


def upgrade(base_path: Path, treasury_path: Path, output_path: Path) -> dict:
    base = json.loads(base_path.read_text(encoding="utf-8"))
    yield_frame = pd.read_csv(treasury_path, dtype=str)
    result = with_erp(base, yield_frame, source=YIELD_SEED_SOURCE)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix="relative-upgrade-", suffix=".json", dir=output_path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(result, stream, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        Path(temporary).replace(output_path)
    finally:
        if Path(temporary).exists():
            Path(temporary).unlink()
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="本地复核：用已校验五年缓存与 cn_10y.csv 生成 ERP 分位")
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--treasury", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = upgrade(args.input, args.treasury, args.output)
    print(f"已验证 {len(result['indexes'])} 只指数的 ERP；写入 {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
