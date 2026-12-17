# -*- coding: utf-8 -*-
"""开新估值任务时的过期清理只能碰估值任务自己的目录。

2026-12-17：jobs/ 下还放着手机后端的数据库（mobile/）和几个缓存目录，此前只看 mtime，
3 天没动过就会被 rmtree 掉。"""
import os
import time

from app.services import valuation_service as vs


def _aged(path, days):
    path.mkdir(parents=True)
    (path / "x").write_text("x", encoding="utf-8")
    t = time.time() - days * 86400
    os.utime(path, (t, t))
    return path


def test_cleanup_removes_only_expired_job_dirs(tmp_path, monkeypatch):
    monkeypatch.setattr(vs, "JOBS", tmp_path)
    monkeypatch.setattr(vs, "_jobs", {
        "old": dict(status="done", created=time.time() - 10 * 86400),
        "run": dict(status="running", created=time.time() - 10 * 86400)})
    gone = [_aged(tmp_path / n, 10) for n in ("TSLA_ee809a74475d", "BRK.B_0123456789ab")]
    kept = [_aged(tmp_path / n, 10) for n in (
        "mobile", "insider_cache", "offering_cache", "segments_cache", "earnings", "f13",
        "TSLA_backup", "aapl_ee809a74475d")]
    fresh = _aged(tmp_path / "NVDA_34b60027717a", 1)
    vs._cleanup_jobs()
    assert not any(p.exists() for p in gone)
    assert all((p / "x").exists() for p in kept + [fresh])
    assert list(vs._jobs) == ["run"]


def test_cleanup_pattern_matches_what_create_valuation_makes():
    """目录名由 create_valuation 拼：代码格式或 uuid 截法一改，清理就会悄悄失效。"""
    import inspect
    import uuid
    src = inspect.getsource(vs.create_valuation)
    assert 'uuid.uuid4().hex[:12]' in src and 'f"{ticker}_{job_id}"' in src
    assert vs._JOB_DIR_RE.fullmatch(f"BRK-B_{uuid.uuid4().hex[:12]}")
