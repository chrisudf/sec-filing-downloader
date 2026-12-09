# -*- coding: utf-8 -*-
"""全体测试的公共设置。"""
import os

# 加票时现算 PE（app/services/pe_ondemand.py）会起子进程去 SEC / Yahoo 取数：测试里一律关掉，
# 要测它的用例自己打开并换上假的 runner（tests/services/test_pe_ondemand.py）
os.environ["MOBILE_PE_ONDEMAND"] = "0"
# pe_rank.main() 跑完主表会接着做 SPY/QQQ 成分股合成（valuation/etf_pe.py，约 600 只成分股联网）：
# 测试里关掉；test_etf_pe 里单独测 main 会不会调它
os.environ["PE_RANK_ETF"] = "0"

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _cheap_password_hash(monkeypatch):
    """密码摘要的现行参数一次要 0.2 秒、32 MB，全套测试里要算几百次：换成一组很轻的。
    要测真实参数和「旧参数登录时重算」的用例自己再改回去（tests/mobile/test_mobile_login_hardening.py）。"""
    from app.mobile import store as mobile_store
    monkeypatch.setattr(mobile_store, "KDF", "scrypt:8:8:1")
