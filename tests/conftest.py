# -*- coding: utf-8 -*-
"""全体测试的公共设置。"""
import os
import sqlite3
import sys

# 加票时现算 PE（app/services/pe_ondemand.py）会起子进程去 SEC / Yahoo 取数：测试里一律关掉，
# 要测它的用例自己打开并换上假的 runner（tests/services/test_pe_ondemand.py）
os.environ["MOBILE_PE_ONDEMAND"] = "0"
# pe_rank.main() 跑完主表会接着做 SPY/QQQ 成分股合成（valuation/etf_pe.py，约 600 只成分股联网）：
# 测试里关掉；test_etf_pe 里单独测 main 会不会调它
os.environ["PE_RANK_ETF"] = "0"

import pytest  # noqa: E402

# 账号库每次提交都等磁盘写完，全套测试要提交几千次、几份并行时互相排队：测试里不等
_connect = sqlite3.connect


def _connect_without_sync(*args, **kwargs):
    con = _connect(*args, **kwargs)
    con.execute("PRAGMA synchronous=OFF")
    return con


sqlite3.connect = _connect_without_sync


@pytest.fixture(autouse=True)
def _cheap_password_hash(monkeypatch):
    """密码摘要的现行参数一次要 0.2 秒、32 MB，全套测试里要算几百次：换成一组很轻的。
    要测真实参数和「旧参数登录时重算」的用例自己再改回去（tests/mobile/test_mobile_login_hardening.py）。"""
    from app.mobile import store as mobile_store
    monkeypatch.setattr(mobile_store, "KDF", "scrypt:8:8:1")


@pytest.fixture(autouse=True)
def _forget_sec_ticker_map():
    """pe_band 一个进程只下载一次 SEC 代码表：测试之间清掉，不然前一个用例的假表会留给后一个。
    脚本按 valuation/ 在 sys.path 上的名字导入，所以这个模块可能有两份。"""
    for name in ("pe_band", "valuation.pe_band"):
        if name in sys.modules:
            sys.modules[name]._cik_table.clear()
