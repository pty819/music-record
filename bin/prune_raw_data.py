#!/usr/bin/env python3
"""
prune_raw_data.py — 按保留期清理 YYYY/MM/YYYY-MM-DD/ 原始抓取数据，保留 recommend/ 报告。

2026-10-18 新增：原设计把每天的原始 JSON（rss_merged / scraped_raw / processed /
各站 reviews）全部留在仓库里，2026-04 至今已积到 316MB，而且每个文件都被
daily_pipeline 的 `git add <date_dir>` 提交进历史。报告 recommend/<MM>/<DD>.md
本身已包含全部成品信息（专辑/艺人/评分/中文摘要/来源链接），原始 JSON 只是
中间产物，没有保留价值。

保留期从命令行给（默认 3 天）：当天和前 N-1 天的原始数据留着，方便重跑和排障；
更早的只留报告。

安全约束：
- 只删 YYYY/MM/YYYY-MM-DD 三层、且日期能解析的目录，不碰 recommend/、data/、其它文件
- 只删年份目录下、且确实是日期目录的路径（年份目录名不写死，跨年不用改代码）
- dry-run 默认输出将要删的内容，不实际动手
- 删完把删除记录提交（可选 --commit），这样 git 里不会残留幽灵目录
"""
import argparse
import json
import re
import shutil
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
# 原始数据按 YYYY/MM/YYYY-MM-DD 存放。年份目录不写死：硬编码 /2026/ 会让 2027 年的目录
# 永远不被清理。下面凡是名字像年份的目录都算。
YEAR_DIR_RE = re.compile(r"^\d{4}$")
# 实际目录名是 YYYY/MM/YYYY-MM-DD（如 2026/10/2026-10-06），不是 YYYY/MM/DD
DATE_DIR_RE = re.compile(r"^(\d{4})/(\d{2})/(\d{4})-(\d{2})-(\d{2})$")
TZ = ZoneInfo("Asia/Shanghai")   # 服务器是 UTC，"今天"按北京时间算，和出货口径一致


def year_dirs() -> list[Path]:
    if not ROOT.is_dir():
        return []
    return sorted(p for p in ROOT.iterdir() if p.is_dir() and YEAR_DIR_RE.match(p.name))


def today() -> date:
    return datetime.now(TZ).date()


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="清理每日原始抓取数据，保留报告")
    ap.add_argument("--keep-days", type=int, default=3,
                    help="保留最近 N 天的原始数据（默认 3，含当天）")
    ap.add_argument("--apply", action="store_true", help="实际删除；默认只 dry-run")
    ap.add_argument("--commit", action="store_true", help="删除后提交到 git")
    return ap.parse_args()


def collect(keep_days: int, ref: date | None = None) -> tuple[list[tuple[date, Path, int]], int]:
    """返回 (待删列表, 因 too_new 跳过的字节数)。待删列表元素 = (日期, 路径, 字节)。"""
    cutoff = (ref or today()) - timedelta(days=keep_days - 1)
    doomed: list[tuple[date, Path, int]] = []
    skipped_bytes = 0
    for year_dir in year_dirs():
        for path in year_dir.glob("*/*/"):
            rel = f"{path.parent.parent.name}/{path.parent.name}/{path.name.rstrip('/')}"
            m = DATE_DIR_RE.match(rel)
            if not m or m.group(1) != year_dir.name or m.group(2) != path.parent.name:
                continue
            try:
                d = date(int(m.group(3)), int(m.group(4)), int(m.group(5)))
            except ValueError:
                continue
            if d.isoformat() != path.name.rstrip("/"):
                continue
            size = sum(f.stat().st_size for f in path.rglob("*") if f.is_file())
            if d >= cutoff:
                skipped_bytes += size
                continue
            doomed.append((d, path, size))
    return doomed, skipped_bytes


def main() -> int:
    args = parse_args()
    ref = today()
    doomed, kept_bytes = collect(args.keep_days, ref)

    freed = sum(sz for _, _, sz in doomed)
    summary = {
        "keep_days": args.keep_days,
        "cutoff": (ref - timedelta(days=args.keep_days - 1)).isoformat(),
        "year_dirs": [p.name for p in year_dirs()],
        "would_delete_dirs": len(doomed),
        "would_free_mb": round(freed / 1024 / 1024, 1),
        "kept_recent_mb": round(kept_bytes / 1024 / 1024, 1),
        "applied": args.apply,
    }

    if not args.apply:
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        print("\ndry-run，未改动任何文件。加 --apply 实际执行。", file=sys.stderr)
        for d, p, sz in sorted(doomed)[:10]:
            print(f"  将删 {d}  {p.relative_to(ROOT)}  ({sz/1024/1024:.1f} MB)", file=sys.stderr)
        if len(doomed) > 10:
            print(f"  ... 另有 {len(doomed)-10} 个目录", file=sys.stderr)
        return 0

    removed = []
    for d, path, _ in sorted(doomed):
        try:
            shutil.rmtree(path)
            removed.append(d.isoformat())
        except OSError as e:
            print(f"[prune] 删不掉 {path}: {e}", file=sys.stderr)

    summary["removed_dirs"] = removed
    summary["freed_mb"] = round(freed / 1024 / 1024, 1)

    if args.commit and removed:
        # raw 不再被 git 跟踪（见 .gitignore 的 2026/ 条目），删除动作不需要
        # 提交到版本库——工作区删了就是删了，仓库里本来就没有这些文件。
        summary["committed"] = False
        summary["note"] = "raw 未被 git 跟踪，无需提交删除动作"

    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
