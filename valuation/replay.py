# -*- coding: utf-8 -*-
"""用现在的引擎重算留档的估值，列出目标价怎么变。改引擎公式之前之后各跑一遍，不联网、不调模型。

用法:
  python valuation/replay.py                          # jobs/ 下全部留档，和当时存的结果比
  python valuation/replay.py --against origin/main    # 和另一个 git 版本的引擎比（同一份输入各算一遍）
  python valuation/replay.py reports/batch-*/*        # 指定留档目录
  python valuation/replay.py --workbook               # 顺带生成 Excel 并逐格核对

留档 = 有 config.json 和 facts.json 的目录（每次估值的工作目录就是）。只读：结果写进临时目录。
和「当时存的结果」比，差异里还含着那之后所有的引擎改动；只想看手上这次改动就用 --against。
"""
import argparse
import json
import os
import subprocess
import sys
import tarfile
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SC = ("bear", "base", "bull")


def run_engine(val_dir: Path, src: Path, out: Path, workbook: bool = False):
    """跑一次引擎 -> (结果, 出错说明)。可选材料按引擎的位置参数顺序传，前一份缺了后面的就不传。"""
    args = [src / "config.json", src / "facts.json", out / "valuation.json"]
    for name in ("filings/manifest.csv", "sections.json", "filings_text.json"):
        if not (src / name).exists():
            break
        args.append(src / name)
    env = {**os.environ, "PYTHONUTF8": "1"}
    steps = [[val_dir / "engine.py", *args]]
    if workbook:
        steps += [[val_dir / "build_report.py", out / "valuation.json", out / "report.xlsx"],
                  [val_dir / "verify_report.py", out / "valuation.json", out / "report.xlsx"]]
    for cmd in steps:
        p = subprocess.run([sys.executable, *map(str, cmd)], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", env=env, cwd=out)
        if p.returncode:
            bad = [ln for ln in p.stdout.splitlines() if ln.startswith("FAIL")]
            tail = (bad or p.stderr.strip().splitlines() or p.stdout.strip().splitlines() or ["?"])
            return None, f"{cmd[0].name}: {'; '.join(tail[-3:])[:300]}"
    return json.loads((out / "valuation.json").read_text(encoding="utf-8")), None


def flags(v):
    """全部红黄旗，当集合比：[(范围, 级别, 文字)]。"""
    return {("全局", *w) for w in map(tuple, v.get("warnings_global") or [])} | {
        (s, *w) for s in SC for w in map(tuple, v["scenarios"][s].get("warnings", []))}


def diff(old, new):
    """两份结果的差异 -> 要打印的行；没有差异就空。"""
    lines = []
    for s in SC:
        a, b = old["scenarios"][s], new["scenarios"][s]
        la, lb = a.get("blend_methods"), b.get("blend_methods")
        if a["blend"] != b["blend"] or la != lb:
            pct = f"（{b['blend'] / a['blend'] - 1:+.1%}）" if a["blend"] else ""
            legs = "" if la == lb else f"  方法 {'/'.join(la or ['?'])} → {'/'.join(lb or ['?'])}"
            lines.append(f"{s:<5}{a['blend']:>10,.1f} → {b['blend']:,.1f}{pct}{legs}")
    if old.get("reverse_dcf") != new.get("reverse_dcf"):
        lines.append(f"反向 DCF {old.get('reverse_dcf')} → {new.get('reverse_dcf')}")
    fa, fb = flags(old), flags(new)
    for mark, rows in (("-", fa - fb), ("+", fb - fa)):
        lines += [f"{mark} [{s}] {'⛔' if lv == 'red' else '⚠'} {msg[:110]}"
                  for s, lv, msg in sorted(rows)]
    return lines


def checkout(ref: str, into: Path) -> Path:
    """把某个 git 版本的 valuation/ 展开到临时目录，不动工作区。"""
    tar = into / "ref.tar"
    subprocess.run(["git", "-C", str(ROOT), "archive", "-o", str(tar), ref, "valuation"], check=True)
    with tarfile.open(tar) as t:
        t.extractall(into, filter="data")
    return into / "valuation"


def main():
    for s in (sys.stdout, sys.stderr):      # 存进文件时 Windows 默认编码里没有「✗」
        s.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("dirs", nargs="*", type=Path, help="留档目录，默认 jobs/ 下全部")
    ap.add_argument("--against", metavar="REF", help="和这个 git 版本的引擎比，而不是和存档的结果比")
    ap.add_argument("--workbook", action="store_true", help="顺带生成 Excel 并核对单元格")
    a = ap.parse_args()
    dirs = [d for d in (a.dirs or sorted((ROOT / "jobs").glob("*")))
            if (d / "config.json").exists() and (d / "facts.json").exists()]
    if not dirs:
        raise SystemExit("没有找到留档（要有 config.json 和 facts.json 的目录）")
    failed = 0
    with tempfile.TemporaryDirectory(prefix="replay-") as tmp:
        tmp = Path(tmp)
        ref = checkout(a.against, tmp) if a.against else None

        def one(item):
            i, d = item
            d = d.resolve()
            for sub in ("new", "old"):
                (tmp / f"{i}" / sub).mkdir(parents=True)
            new, err = run_engine(ROOT / "valuation", d, tmp / f"{i}" / "new", a.workbook)
            if ref:
                old, old_err = run_engine(ref, d, tmp / f"{i}" / "old")
            else:
                f = d / "valuation.json"
                old, old_err = ((json.loads(f.read_text(encoding="utf-8")), None) if f.exists()
                                else (None, "没有存档的结果"))
            return d, new, err, old, old_err

        with ThreadPoolExecutor(max_workers=min(6, os.cpu_count() or 2)) as ex:
            for d, new, err, old, old_err in ex.map(one, enumerate(dirs)):
                if err:
                    failed += 1
                    print(f"✗ {d.name}  {err}")
                elif old_err:
                    print(f"? {d.name}  算得出来，但没有可比的：{old_err}")
                else:
                    lines = diff(old, new)
                    print(f"{'≠' if lines else '='} {d.name}  {new['date']}  现价 {new['meta']['price']}")
                    for ln in lines:
                        print("    " + ln)
    print(f"\n{len(dirs)} 份留档，{failed} 份算不出来")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
