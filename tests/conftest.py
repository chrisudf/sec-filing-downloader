# -*- coding: utf-8 -*-
"""全体测试的公共设置。"""
import os

# 加票时现算 PE（app/pe_ondemand.py）会起子进程去 SEC / Yahoo 取数：测试里一律关掉，
# 要测它的用例自己打开并换上假的 runner（tests/test_pe_ondemand.py）
os.environ["MOBILE_PE_ONDEMAND"] = "0"
# pe_rank.main() 跑完主表会接着做 SPY/QQQ 成分股合成（valuation/etf_pe.py，约 600 只成分股联网）：
# 测试里关掉；test_etf_pe 里单独测 main 会不会调它
os.environ["PE_RANK_ETF"] = "0"
