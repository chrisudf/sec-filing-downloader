# -*- coding: utf-8 -*-
"""全体测试的公共设置。"""
import os

# 加票时现算 PE（app/pe_ondemand.py）会起子进程去 SEC / Yahoo 取数：测试里一律关掉，
# 要测它的用例自己打开并换上假的 runner（tests/test_pe_ondemand.py）
os.environ["MOBILE_PE_ONDEMAND"] = "0"
