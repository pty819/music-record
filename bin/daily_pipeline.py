#!/usr/bin/env python3
"""music-daily-recs 出货管道。无 Kanban AND 门。

08:10（Asia/Shanghai）cron 跑整条：
  git pull → RSS → HTML → 接入成文章 → 跨日台账过滤 → LLM 抽取（每篇文章 → 它评述的 N 张发行）
  → 同日合并 / 跨日抑制 → 报告（markdown，唯一的成品）→ git push → 记进本地台账库
  → 末尾 spawn Camofox worker

增量 / watchdog 复用本脚本：
  - 缺报告 → 出货
  - 报告已在 origin → 只给"还没有结果 / 上次失败"的文章做抽取，其余一律冻结
  - Camofox 站的尾巴文件晚到了 → 下次运行自动补上

出货不依赖任何 worker complete。Boomkat / JazzTokyo 失败不得挡住当天报告。

每一步的细节在各模块里：rec_ingest（抓取产物 → 文章）、rec_llm（文章 → 发行，唯一调 LLM 的地方）、
rec_render（合并 / 抑制 / 排序 / 渲染）、rec_ledger（跨日台账）。
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

# 归档日 / 页脚统一用北京时间（cron 是 Asia/Shanghai 08:10 触发）。
# 服务器仍是 UTC：date.today() 与 datetime.now() 会取到 UTC 日期 / 时间，
# 导致 08:10 触发时把当天报告写进前一天目录、页脚写 00:xx。
TZ = ZoneInfo("Asia/Shanghai")

# MUSIC_RECORD_ROOT 仅供测试沙箱覆盖；生产默认不变。
ROOT = Path(os.environ.get("MUSIC_RECORD_ROOT", "/home/liyifan/music-record"))
# 代码位置。沙箱里 ROOT 指向临时目录，脚本仍然从真实的 bin/ 跑。
CODE = Path(__file__).resolve().parent
# 子进程脚本从代码所在目录跑（沙箱自带 bin/ 时优先用沙箱的，兼容旧测试的布局）。
BIN = ROOT / "bin" if (ROOT / "bin" / "rec_llm.py").exists() else CODE
if str(CODE) not in sys.path:
    sys.path.insert(0, str(CODE))

# 生产用 /tmp 下的全局锁。沙箱（MUSIC_RECORD_ROOT）用自己的锁：测试要是占着生产的锁，
# 恰好撞上 08:10 的 cron，那一次生产运行会以为"另一条管道正在跑"而直接退出，当天不出货。
LOCK_PATH = (ROOT / ".pipeline.lock") if os.environ.get("MUSIC_RECORD_ROOT") else Path("/tmp/music-daily-recs.lock")
_HERMES_HOME = Path.home() / ".hermes" / "hermes-agent"
STUCK_STATUSES = ("blocked", "todo", "ready", "running", "review", "triage", "scheduled")
SCHEMA = 2
# v1（一个 URL = 一张专辑）时代出的日报到这一天为止；2026-12-05 起的日报都是 v2 出的。
# 成品保护靠它区分 v1 / v2：按日期判断，不看有没有结构化记录（v1 的日报没有，v2 的记录在本地台账库里）。
LAST_V1_DAY = date(2026, 12, 4)


def _log(msg: str) -> None:
    print(msg, flush=True)


def run(
    cmd: list[str],
    *,
    cwd: Path = ROOT,
    timeout: int | None = None,
    check: bool = True,
    capture: bool = False,
) -> subprocess.CompletedProcess:
    _log(f"$ {' '.join(cmd)}")
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        timeout=timeout,
        check=check,
        text=True,
        capture_output=capture,
    )


def date_dir_for(d: date) -> Path:
    return ROOT / d.strftime("%Y") / d.strftime("%m") / d.isoformat()


def report_path_for(d: date) -> Path:
    return ROOT / "recommend" / d.strftime("%Y") / d.strftime("%m") / f"{d.isoformat()}.md"


def acquire_lock() -> int:
    fd = os.open(str(LOCK_PATH), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        _log("另一条管道正在跑（flock），本进程退出 0，避免双开评分。")
        sys.exit(0)
    os.write(fd, f"{os.getpid()} {datetime.now().isoformat()}\n".encode())
    return fd


def git_pull() -> None:
    r = run(["git", "pull", "--ff-only", "origin", "main"], check=False, timeout=120)
    if r.returncode != 0:
        _log("git pull 失败，继续用磁盘上的代码出货。")


def scrape_rss(date_dir: Path, days: str, ref_date: date | None = None) -> None:
    date_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable,
        str(BIN / "fast-rss-scrape.py"),
        "--days",
        days,
        "-o",
        str(date_dir / "rss_merged.json"),
    ]
    # 透传基准日：fast-rss-scrape.py 缺省用 datetime.now(timezone.utc).date()，
    # 服务器是 UTC，08:10 北京触发时该值比归档日早一天，抓取窗口整体错位。
    if ref_date is not None:
        cmd += ["--date", ref_date.isoformat()]
    run(cmd, timeout=3600)


def scrape_html(date_dir: Path, days: str) -> None:
    date_dir.mkdir(parents=True, exist_ok=True)
    run(
        [
            sys.executable,
            str(BIN / "scrape_html_parallel.py"),
            "--out-dir",
            str(date_dir),
            "--days",
            days,
            "--timeout",
            "180",
        ],
        timeout=3600,
    )
    stray = ROOT / "html_reviews.json"
    dest = date_dir / "html_reviews.json"
    if stray.exists() and not dest.exists():
        stray.replace(dest)
        _log(f"已把 CWD html_reviews.json 挪到 {dest}")


# ── 抽取 ───────────────────────────────────────────────────


def _load_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {"items": data}


def load_processed(date_dir: Path, d: date, log=_log, *, migrate: bool = True) -> dict:
    """读当天的 processed.json（v2）。

    旧格式（schema 1，一个 URL 一条）不能增量：migrate=True 时把它改名成 processed.v1.json 让路，
    从零开始抽取；migrate=False 时原样留着并返回空结果，由调用方决定怎么办。
    """
    path = date_dir / "processed.json"
    proc = _load_json(path)
    if (proc.get("meta") or {}).get("schema") == SCHEMA:
        proc.setdefault("articles", {})
        proc.setdefault("meta", {})
        return proc
    if proc:
        if not migrate:
            return {}
        backup = date_dir / "processed.v1.json"
        path.replace(backup)
        log(f"processed.json 是旧格式（一个 URL 一条），已改名为 {backup.name}；今天按 v2 重新抽取。")
    return {"meta": {"schema": SCHEMA, "date": d.isoformat(), "llm": {}, "llm_runs": [],
                     "history_dropped": 0, "incremental_runs": []},
            "articles": {}}


def _needs_retry(rec: dict) -> bool:
    """上次没拿到结果（整篇失败、某一段失败、输出解析不了）→ 下次重试。
    被截断但已取回部分结果的（partial）不重试：再跑一次多半还是截断，白烧 token。"""
    if rec.get("error"):
        return True
    return any("all-failed" in e or "无法解析" in e for e in rec.get("errors") or [])


def _article_record(a: dict, res: dict) -> dict:
    rec = {"url": a.get("url"), "site_id": a.get("site_id"), "source": a.get("source"),
           "pub_date": a.get("pub_date"), "title": a.get("title"), "archive_pick": bool(a.get("archive_pick")),
           "tags": a.get("tags") or "", "at": datetime.now(TZ).isoformat(timespec="seconds")}
    for k in ("kind", "article_summary", "dropped", "errors", "calls", "provider", "partial", "error"):
        rec[k] = res.get(k)
    for field in ("releases", "mentions"):
        rec[field] = [
            dict(r, source=a.get("source"), url=a.get("url"), site_id=a.get("site_id"), pub_date=a.get("pub_date"),
                 from_kind=res.get("kind"), from_title=a.get("title"),
                 archive_pick=bool(a.get("archive_pick")), tags=a.get("tags") or "")
            for r in res.get(field) or []
        ]
    return rec


def _save_processed(path: Path, proc: dict, history_dropped: int) -> None:
    arts = proc["articles"]
    meta = proc["meta"]
    meta["total"] = len(arts)
    meta["history_dropped"] = history_dropped
    meta["processed_at"] = datetime.now(TZ).isoformat(timespec="seconds")
    meta["done_keys"] = sorted(k for k, r in arts.items() if not r.get("error"))
    meta["error_keys"] = sorted(k for k, r in arts.items() if _needs_retry(r))
    meta["partial_keys"] = sorted(k for k, r in arts.items() if r.get("partial"))
    path.write_text(json.dumps(proc, indent=2, ensure_ascii=False), encoding="utf-8")


def ingest(date_dir: Path) -> list[dict]:
    """抓取产物（rss_merged.json + *_reviews.json）→ 文章列表。没有产物就是空列表。"""
    from rec_ingest import build_articles

    doc = build_articles(date_dir)
    sources = doc.get("meta", {}).get("merged_from") or {}
    _log(f"接入 {len(doc['articles'])} 篇文章，来自 {len(sources)} 个来源文件")
    return doc["articles"]


def extract_day(d: date, date_dir: Path, *, max_workers: int = 2, log=_log) -> dict:
    """当天所有文章的抽取结果（processed.json v2）。已经拿到结果的文章不再调 LLM。

    本次运行抽了哪些文章记在 meta.last_run：{"new": [key], "retried": [key], "settled": n}。
    """
    from rec_ledger import build_ledger
    from rec_llm import extract_article
    import provider_failover

    proc_path = date_dir / "processed.json"
    proc = load_processed(date_dir, d, log)
    done = proc["articles"]
    last = proc["meta"]["last_run"] = {"new": [], "retried": [], "settled": 0}
    articles = ingest(date_dir)
    ledger = build_ledger(ROOT, d, log=log)
    log(f"台账（{d.isoformat()} 之前）：{ledger.stats()}")

    # 历史去重的计数每次从头数（每轮都重新接入当天的全部文章），不从上次的 meta 里累加
    history_dropped = 0
    todo: list[dict] = []
    seen: set[str] = set()
    for a in articles:
        k = a["key"]
        if k in done:
            if _needs_retry(done[k]):
                last["retried"].append(k)
            else:
                continue
        elif ledger.seen_url(a["url"]):
            # 跨天去重：之前推过的文章不再调 LLM、不再入账（HTML 层的"最新乐评"列表页会停留数周）
            history_dropped += 1
            continue
        else:
            last["new"].append(k)
        if k not in seen:
            seen.add(k)
            todo.append(a)
    if not todo:
        _save_processed(proc_path, proc, history_dropped)
        log(f"没有需要抽取的文章（已处理 {len(done)} 篇，此前推过 {history_dropped} 篇）。")
        return proc

    log(f"抽取 {len(todo)} 篇（新 {len(last['new'])}，重试 {len(last['retried'])}），并发 {max_workers}，"
        f"模型 {provider_failover.PROVIDERS[0]['label']}")
    usage0 = provider_failover.get_usage()
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {pool.submit(extract_article, a): a for a in todo}
        for i, fut in enumerate(as_completed(futures), 1):
            a = futures[fut]
            try:
                res = fut.result()
            except Exception as e:  # extract_article 自己不抛；这里是兜底，不能让一篇拖垮一天
                res = {"kind": "", "article_summary": "", "releases": [], "mentions": [], "dropped": [],
                       "calls": 0, "provider": "", "error": "all-failed", "partial": False,
                       "errors": [f"未预期的异常: {e!r}"]}
            done[a["key"]] = _article_record(a, res)
            if not res["error"]:
                last["settled"] += 1
            note = f" ⚠ {res['errors'][0][:90]}" if res["errors"] else ""
            log(f"  [{i}/{len(todo)}] {a['site_id']}: {res['kind'] or res['error']} → "
                f"{len(res['releases'])} 张发行"
                + (f"，{len(res['mentions'])} 条提及" if res["mentions"] else "") + note)
            # 每篇落盘：进程被杀 / 配额中途用尽，已完成的结果不丢，下次从这里接着跑
            _save_processed(proc_path, proc, history_dropped)

    usage = provider_failover.get_usage()
    run_usage = {k: usage[k] - usage0[k] for k in usage}
    llm = proc["meta"].setdefault("llm", {})
    for k, v in run_usage.items():
        llm[k] = round(llm.get(k, 0) + v, 1)
    llm["provider"] = "、".join(sorted({r.get("provider") for r in done.values() if r.get("provider")})) \
        or llm.get("provider", "")
    proc["meta"].setdefault("llm_runs", []).append({"at": datetime.now(TZ).isoformat(timespec="seconds"),
                                                    "articles": len(todo), "settled": last["settled"], **run_usage})
    _save_processed(proc_path, proc, history_dropped)
    _log(f"抽取完成：{last['settled']}/{len(todo)} 篇拿到结果；本次 LLM {int(run_usage['calls'])} 次调用，"
         f"输入 {int(run_usage['input_tokens'])} / 输出 {int(run_usage['output_tokens'])} token，"
         f"用时 {run_usage['seconds'] / 60:.1f} 分")
    return proc


def assemble(d: date, proc: dict, log=_log) -> dict:
    from rec_ledger import build_ledger
    from rec_render import assemble_day

    return assemble_day(proc, build_ledger(ROOT, d, log=log))


def write_report(d: date, day: dict) -> Path:
    from rec_render import write_markdown

    out = report_path_for(d)
    write_markdown(day, out)
    _log(f"报告 → {out}（推荐 {day['stats']['recommended']} 条）")
    return out


def record_ledger(day: dict) -> None:
    """报告 push 成功之后，把这一天的发行 / 提及 / 文章 URL 记进本地台账库（data/music_ledger.db，不进仓库）。

    只记 push 成功的：没发出去的报告不进台账，不会压掉之后真正发得出去的推荐。
    """
    from rec_ledger import record_day

    try:
        n = record_day(ROOT, day)
    except Exception as e:      # 报告已经 push 了，台账记不上不能让整次运行算失败
        _log(f"⚠ 台账库写入失败（{e}）：{day.get('date')} 这一天没有入账，明天的去重不知道它。"
             f"修法：python3 bin/rec_ledger.py --import（按日报的标题行补进库，结构化的身份就没了）。")
        return
    _log(f"台账库已记入 {day.get('date')}：{n} 行发行 / 提及。")


def incremental_update(d: date, date_dir: Path, *, skip_push: bool = False, max_workers: int = 2) -> str:
    """报告已经出过货的当天：只抽取"还没有结果 / 上次失败"的文章，其余一律冻结。

    - 身份键 = 文章的规范化 URL。
    - 没有需要抽取的文章 → 不重写报告、不 commit、不 push。
    - 新文章全部失败 → 报告原样保留，不 push（失败原因已在 processed.json 里，下次再试）。
    返回状态字符串：noop / all-failed / degraded / updated。
    """
    proc = extract_day(d, date_dir, max_workers=max_workers)
    last = proc["meta"]["last_run"]
    done = proc["articles"]
    fixed = [k for k in last["retried"] if not _needs_retry(done[k])]
    newly_settled = [k for k in last["new"] if not done[k].get("error")] + fixed
    if not last["new"] and not last["retried"]:
        _log(f"增量 {d.isoformat()}: 无新文章，不重写报告，不 push。")
        return "noop"
    if not newly_settled:
        _log(f"增量 {d.isoformat()}: 新文章抽取全部失败，保留现有报告，不 push。")
        return "all-failed"
    if _mostly_failed(proc) and legacy_report_on_origin(d):
        _log(f"增量 {d.isoformat()}: 需要 LLM 的文章里过半仍没拿到结果，origin 上还是 v1 的日报——"
             f"保留它，不 push。失败的文章下次继续重试。")
        return "degraded"

    day = assemble(d, proc)
    write_report(d, day)
    pushed = False
    if not skip_push:
        pushed = git_push_daily(
            d,
            msg=f"music-recs: {d.isoformat()} incremental +{len(newly_settled)} articles "
                f"(releases {day['stats']['recommended']})",
        )
        if pushed:
            record_ledger(day)
    proc["meta"].setdefault("incremental_runs", []).append({
        "at": datetime.now(TZ).isoformat(timespec="seconds"),
        "new": len(last["new"]), "retried_ok": len(fixed), "releases": day["stats"]["recommended"],
        "pushed": pushed,
    })
    _log(f"增量 {d.isoformat()}: 新拿到结果 {len(newly_settled)} 篇（新 {len(last['new'])}，"
         f"重试成功 {len(fixed)}），现在推荐 {day['stats']['recommended']} 条")
    return "updated"


def git_push_daily(d: date, msg: str | None = None) -> bool:
    report = report_path_for(d)
    # 只提交成品：日报 + 归档增量。两类文件不进仓库：
    #   - raw 中间产物（date_dir 下的 rss_merged / processed / *_reviews.json）：可再生的中间态，
    #     按策略只保留 3 天。
    #   - 本地台账库 data/music_ledger.db：跨日去重的账本（v1 的 data/music_archive.db 也是这么办的）。
    #     GitHub 上只放整理干净的日报（用户 2026-12-07 的要求）。
    #
    # ⚠️ 必须的（日报）和可有可无的（归档增量）分两次 add：`git add a b` 里只要有一个
    # 路径不存在，整条命令就 fatal，a 也不会被加进去——日报明明生成了却报"没进 index"。
    # 归档文件只在当天抓过 fluid_radio 时才有变化，不能让它拖累成品。
    run(["git", "add", "--", str(report.relative_to(ROOT))], check=False)
    # 被忽略的路径会让 git add 打印提示并以非零退出；这里不看它的退出码，
    # 由下面的 git ls-files --error-unmatch 确认成品真的进了 index。
    run(["git", "add", "--", "data/fluid_radio_archive.json"], check=False)
    # ⚠️ `git add` 撞上 .gitignore 时会打印 "ignored by one of your .gitignore
    # files" 并跳过该文件，但退出码仍是 0 —— commit 照样成功、push 照样成功，
    # 成品日报却根本没进仓库。实测 2026-10-20 踩中：.gitignore 里无锚定的
    # `2026/` 把 recommend/2026/ 一起排除了。
    # 所以 add 之后必须显式确认报告真的进了 index，否则直接失败。
    rel = str(report.relative_to(ROOT))
    tracked = subprocess.run(
        ["git", "ls-files", "--error-unmatch", rel],
        cwd=str(ROOT),
        check=False,
        capture_output=True,
        text=True,
    )
    if tracked.returncode != 0:
        raise SystemExit(
            f"❌ {rel} 没有进入 git index（多半被 .gitignore 挡住了）。\n"
            f"   成品没进仓库，push 成功也不算数。\n"
            f"   排查：git check-ignore -v {rel}\n"
            f"   若命中 .gitignore 里的目录规则，记得加前导斜杠锚定到仓库根"
            f"（如 `/2026/` 而不是 `2026/`），否则会连 recommend/ 下的成品一起排除。"
        )
    # 日更提交不带日志
    for extra in list(date_dir_for(d).glob("*_log.txt")) + list(date_dir_for(d).glob("*.log")):
        run(["git", "reset", "HEAD", "--", str(extra.relative_to(ROOT))], check=False)
    run(["git", "reset", "HEAD", "--", "logs/"], check=False)
    status = subprocess.run(
        ["git", "diff", "--cached", "--quiet"],
        cwd=str(ROOT),
        check=False,
    )
    if status.returncode == 0:
        _log("没有要提交的日更文件（可能已经 push 过）。")
        return False
    msg = msg or f"music-recs: {d.isoformat()} daily recommendations"
    r = run(["git", "commit", "-m", msg], check=False)
    if r.returncode != 0:
        _log("git commit 无变更或失败。")
        return False
    r = run(["git", "push", "origin", "main"], check=False, timeout=180)
    if r.returncode != 0:
        raise SystemExit("git push 失败，报告已在本地。看上面的实际错误，不要归因 GFW。")
    _log(f"已 push origin/main：{msg}")
    return True


def spawn_swarm() -> None:
    r = run([sys.executable, str(BIN / "kanban-swarm.py"), "--confirm"], check=False, timeout=120)
    if r.returncode != 0:
        _log(f"kanban-swarm.py 失败 rc={r.returncode}。出货已完成，探索 worker 未创建。")


def sweep_music_kanban() -> dict[str, int]:
    """07:00：music tenant 卡死任务 complete + 全部未归档任务 archive。

    只动 tenant=music。出货不依赖看板，所以 running/blocked 到点一律收掉，
    避免第二天看板堆僵尸卡。complete 失败（例如 parent 未满足）就直接 archive。
    """
    counts = {"completed": 0, "archived": 0, "failed": 0}
    if str(_HERMES_HOME.resolve()) not in sys.path:
        sys.path.insert(0, str(_HERMES_HOME.resolve()))
    try:
        from hermes_cli import kanban_db as kb  # type: ignore
        from hermes_cli.kanban_db_connect import connect_closing  # type: ignore
    except ImportError as e:
        _log(f"sweep_music_kanban: 无法导入 kanban_db ({e})")
        return counts

    with connect_closing() as conn:
        open_tasks = list(kb.list_tasks(conn, tenant="music", include_archived=False))
        stuck = [t for t in open_tasks if t.status in STUCK_STATUSES]
        for t in stuck:
            ok = False
            try:
                ok = kb.complete_task(
                    conn,
                    t.id,
                    summary="watchdog sweep: stale music task closed",
                    metadata={"swept_by": "daily_watchdog", "prior_status": t.status},
                )
            except Exception:
                ok = False
            if ok:
                counts["completed"] += 1
            else:
                counts["failed"] += 1

        leftover = list(kb.list_tasks(conn, tenant="music", include_archived=False))
        for t in leftover:
            try:
                if kb.archive_task(conn, t.id):
                    counts["archived"] += 1
                else:
                    counts["failed"] += 1
            except Exception:
                counts["failed"] += 1
        # complete 可能把 parent-gated 子卡放成 ready，再扫一次免得 dispatcher 接走
        leftover = list(kb.list_tasks(conn, tenant="music", include_archived=False))
        for t in leftover:
            try:
                if kb.archive_task(conn, t.id):
                    counts["archived"] += 1
            except Exception:
                counts["failed"] += 1
    return counts


def _on_origin(rel: str) -> bool:
    r = subprocess.run(["git", "cat-file", "-e", f"origin/main:{rel}"],
                       cwd=str(ROOT), capture_output=True, text=True)
    return r.returncode == 0


def report_on_origin(d: date) -> bool:
    return _on_origin(f"recommend/{d.strftime('%Y')}/{d.strftime('%m')}/{d.isoformat()}.md")


def legacy_report_on_origin(d: date) -> bool:
    """origin 上有这一天的日报，而它是 v1（一个 URL = 一张专辑）时代出的。

    按日期判断（LAST_V1_DAY）：v1 的日报没有任何结构化记录，v2 的结构化身份在本地台账库里、不进仓库。
    """
    return d <= LAST_V1_DAY and report_on_origin(d)


def _mostly_failed(proc: dict) -> bool:
    """需要调 LLM 的文章里（至少 5 篇时）过半没拿到结果。"""
    recs = [r for r in proc["articles"].values() if r.get("kind") not in ("spam", "title_only")]
    failed = sum(1 for r in recs if r.get("error"))
    return len(recs) >= 5 and failed * 2 > len(recs)


def newest_reviews_mtime(date_dir: Path) -> float:
    """当天最晚的原始抓取文件时间。

    ⚠️ 必须覆盖 rss_merged.json：接入的输入是 rss_merged.json + *_reviews.json 两类，
    只看 *_reviews.json 会漏掉 RSS 层的补抓——2026-10-23 补抓 bandcamp_daily 时就因此没触发增量。
    """
    mtimes = []
    for p in list(date_dir.glob("*_reviews.json")) + [date_dir / "rss_merged.json"]:
        try:
            mtimes.append(p.stat().st_mtime)
        except OSError:
            continue
    return max(mtimes) if mtimes else 0.0


def processed_mtime(date_dir: Path) -> float:
    p = date_dir / "processed.json"
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


def has_retryable(date_dir: Path) -> bool:
    """当天的 processed.json 里还有没拿到结果的文章（上一轮配额用尽 / 网络挂了）。"""
    proc = _load_json(date_dir / "processed.json")
    return bool((proc.get("meta") or {}).get("error_keys"))


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="music-daily-recs 出货管道（文章 → 发行 → 日报）")
    p.add_argument("--date", help="YYYY-MM-DD，默认今天（北京时间）")
    p.add_argument("--days", default="1.5")
    p.add_argument("--skip-scrape", action="store_true", help="跳过 RSS/HTML，用已有 JSON")
    p.add_argument("--skip-swarm", action="store_true", help="不创建 Camofox worker")
    p.add_argument("--skip-score", action="store_true", help="跳过 LLM 抽取，用已有 processed.json 重新出报告")
    p.add_argument("--skip-push", action="store_true")
    p.add_argument("--max-workers", type=int, default=2, help="LLM 并发（默认 2；备用 provider 对 RPM 敏感）")
    p.add_argument(
        "--if-needed",
        action="store_true",
        help="watchdog：报告已在 origin/main 且无更新尾巴则静默退出",
    )
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    lock_fd = acquire_lock()
    try:
        os.chdir(ROOT)
        d = date.fromisoformat(args.date) if args.date else datetime.now(TZ).date()
        date_dir = date_dir_for(d)
        date_dir.mkdir(parents=True, exist_ok=True)

        ship = True
        incremental = False
        on_origin = False
        if args.if_needed:
            subprocess.run(
                ["git", "fetch", "origin", "main"],
                cwd=str(ROOT),
                check=False,
                timeout=60,
                capture_output=True,
            )
            on_origin = report_on_origin(d)
            stale_tail = newest_reviews_mtime(date_dir) > processed_mtime(date_dir) + 1
            # 上一轮有文章没拿到结果（配额用尽、网络挂）也算"需要补货"：报告脚注写的"下次运行自动重试"
            # 靠这里兑现，不能只等新尾巴文件
            retryable = has_retryable(date_dir)
            ship = (not on_origin) or stale_tail or retryable
            # 报告已在 origin 且有 v2 的 processed.json → 只补缺的文章，已出的结果冻结
            incremental = on_origin and (date_dir / "processed.json").exists()
            if ship:
                _log(f"watchdog 补货 {d.isoformat()}: on_origin={on_origin} stale_tail={stale_tail} "
                     f"retryable={retryable}")
                args.skip_scrape = (date_dir / "rss_merged.json").exists()
                args.skip_swarm = True

        if ship and incremental:
            git_pull()
            status = incremental_update(d, date_dir, skip_push=args.skip_push, max_workers=args.max_workers)
            _log(f"INCREMENTAL {d.isoformat()} status={status}")
        elif ship:
            git_pull()

            if not args.skip_scrape:
                scrape_rss(date_dir, args.days, d)
                scrape_html(date_dir, args.days)

            if args.skip_score:
                proc = load_processed(date_dir, d, migrate=False)
                if not proc.get("articles"):
                    raise SystemExit("--skip-score 需要当天已有 v2 的 processed.json（且里面有抽取结果）")
            else:
                proc = extract_day(d, date_dir, max_workers=args.max_workers)
            day = assemble(d, proc)
            s = day["stats"]

            # 成品保护：origin 上已经有这一天的报告、而这次手里没有任何文章
            # （原始数据被清理 / 抓取全挂）→ 不能拿一份空报告把它盖掉
            if not s["articles"] and report_on_origin(d):
                _log(f"⚠ {d.isoformat()} 的报告已在 origin，但这次没有可用的文章（原始数据不在了？），"
                     f"保留现有报告，不 push。")
                pushed = False
            elif _mostly_failed(proc) and legacy_report_on_origin(d):
                # 成品保护 2：origin 上还是 v1 的日报，而这次过半文章没抽到（配额用尽 / 网络挂）
                # → 不能拿一份残缺的 v2 报告把它盖掉。失败原因已记在 processed.json，下次 --if-needed 重试；
                # 重试到不再过半失败才换成 v2 报告。v2 报告自己带"未完成"脚注，重写只会更完整，不受这条限制。
                _log(f"⚠ {d.isoformat()}：需要 LLM 的文章里过半没抽到，origin 上还是 v1 的日报，"
                     f"保留现有报告，不 push。")
                pushed = False
            else:
                write_report(d, day)
                pushed = False
                if not args.skip_push:
                    pushed = git_push_daily(d)
                    if pushed:
                        record_ledger(day)

            if not args.skip_swarm:
                spawn_swarm()

            # 清理 3 天前的原始抓取数据，只留 recommend/ 报告。
            # 原始 JSON 是中间态：报告已经覆盖成品信息，留在工作区里只会占地方。
            # 测试沙箱必须跳过：沙箱里的日期目录是固定 fixture，在 3 天保留窗口外，
            # prune 会把它们当成过期数据删掉。
            if os.environ.get("MUSIC_RECORD_ROOT"):
                _log("测试沙箱模式，跳过原始数据清理。")
            else:
                prune_rc = subprocess.run(
                    [sys.executable, str(BIN / "prune_raw_data.py"),
                     "--keep-days", "3", "--apply", "--commit"],
                    cwd=str(ROOT), check=False, timeout=600,
                ).returncode
                if prune_rc != 0:
                    _log(f"清理原始数据失败 rc={prune_rc}，不影响已 push 的报告。")

            llm = (proc.get("meta") or {}).get("llm") or {}
            _log(
                f"DONE {d.isoformat()} raw={s['articles']} kept={s['recommended']} pushed={pushed} "
                f"report={report_path_for(d)} releases={s['releases']} repeats={s['repeats']} "
                f"mentions={s['mentions']} news={s['news']} failed={s['failed']} "
                f"llm_calls={int(llm.get('calls') or 0)} out_tokens={int(llm.get('output_tokens') or 0)}"
            )

        if args.if_needed:
            if os.environ.get("MUSIC_RECORD_ROOT"):
                # 沙箱里绝不碰真实的看板数据库：complete / archive 的是不可撤销的写操作
                _log("测试沙箱模式，跳过看板清理。")
                return 0
            swept = sweep_music_kanban()
            if swept["completed"] or swept["archived"] or swept["failed"]:
                _log(
                    f"kanban sweep music: completed={swept['completed']} "
                    f"archived={swept['archived']} failed={swept['failed']}"
                )
            elif not ship:
                return 0  # 无补货、无僵尸卡：空 stdout，不投递
        return 0
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


if __name__ == "__main__":
    sys.exit(main())
