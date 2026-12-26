# -*- coding: utf-8 -*-
"""本机拉备份的脚本（scripts/mobile_backup_pull.ps1）：用假的 scp 真跑一遍。只在 Windows 上跑。"""
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "mobile_backup_pull.ps1"
pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows 的脚本")

# 假 scp：把 remote.db 拷到最后一个参数（xcopy / copy 会保留修改时间），或者照 fail.txt 报错
FAKE_SCP = """@echo off
set "here=%~dp0"
if exist "%here%fail.txt" (
  type "%here%fail.txt" 1>&2
  exit /b 1
)
if exist "%here%warn.txt" type "%here%warn.txt" 1>&2
:next
set "last=%~1"
shift
if not "%~1"=="" goto next
copy /y "%here%remote.db" "%last%" >nul
"""


@pytest.fixture
def pull(tmp_path):
    fake, dest = tmp_path / "bin", tmp_path / "dest"
    fake.mkdir()
    dest.mkdir()
    (fake / "scp.cmd").write_text(FAKE_SCP, encoding="ascii")
    con = sqlite3.connect(fake / "remote.db")
    con.execute("CREATE TABLE t (x)")
    con.commit()
    con.close()
    # 只测存哪里、删哪些；弹通知换成空函数，免得测试往桌面上弹
    script = tmp_path / "pull.ps1"
    s = SCRIPT.read_text(encoding="utf-8-sig")
    call = '        Show-Failure "$_"'
    assert s.count(call) == 1
    script.write_text(s.replace(call, '        Write-Log "通知: $_"'), encoding="utf-8-sig")

    def run(days_old=0, content=None):
        if content is not None:
            (fake / "remote.db").write_bytes(content)
        t = time.time() - days_old * 86400
        os.utime(fake / "remote.db", (t, t))
        env = {k: v for k, v in os.environ.items() if k != "SEC_BACKUP_PULL_HEARTBEAT_URL"}
        env["PATH"] = f"{fake};{env['PATH']}"
        r = subprocess.run([shutil.which("powershell"), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                            str(script), "-Pull", "-Server", "root@example.invalid", "-Dest", str(dest)],
                           env=env, capture_output=True, timeout=120)
        return r.returncode, sorted(p.name for p in dest.glob("mobile-*.db")), \
            (dest / "pull.log").read_text(encoding="utf-8-sig")
    run.dir, run.dest = fake, dest
    return run


def _name(days_old):
    return f"mobile-{datetime.now() - timedelta(days=days_old):%Y%m%d}.db"


def test_named_after_the_day_it_was_made(pull):
    code, files, log = pull(days_old=1)
    assert (code, files) == (0, [_name(1)]) and "已存" in log


def test_a_stale_backup_is_a_failure_and_deletes_nothing(pull):
    for d in range(40, 45):
        (pull.dest / _name(d)).write_bytes(b"old")
    code, files, log = pull(days_old=5)
    assert code != 0 and len(files) == 5 and "每日备份停了" in log.split("通知:")[1]


def test_only_a_database_is_kept(pull):
    code, files, log = pull(content=b"404 page not found, long enough")
    assert code != 0 and files == [] and "不是数据库" in log
    assert not list(pull.dest.glob("*.tmp"))


def test_the_reason_reaches_the_log(pull):
    (pull.dir / "fail.txt").write_text("Permission denied (publickey).\n", encoding="ascii")
    code, files, log = pull()
    assert code != 0 and files == [] and "Permission denied" in log and "失败：" in log


def test_a_warning_does_not_stop_the_pull(pull):
    (pull.dir / "warn.txt").write_text("Warning: added host key\n", encoding="ascii")
    code, files, log = pull()
    assert (code, files) == (0, [_name(0)]) and "added host key" in log


def test_old_ones_go_by_date_but_three_always_stay(pull):
    for d in (10, 29, 31, 60):
        (pull.dest / _name(d)).write_bytes(b"old")
    assert pull()[1] == sorted([_name(0), _name(10), _name(29)])
    for d in (10, 29):
        (pull.dest / _name(d)).unlink()
    for d in (50, 60, 70):
        (pull.dest / _name(d)).write_bytes(b"old")
    assert pull()[1] == sorted([_name(0), _name(50), _name(60)])
