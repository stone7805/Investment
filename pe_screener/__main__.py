# -*- coding: utf-8 -*-
"""允许通过 `python -m pe_screener` 直接运行指数 5 年 PE 百分位筛选程序。"""
from .fetch import main

if __name__ == "__main__":
    raise SystemExit(main())
