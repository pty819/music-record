"""端到端：把 daily_pipeline.py 当子进程跑在沙箱里。

数据  2026-12-04 当天真实的抓取产物（tests/fixtures/day_2026-12-04/）+ 旧管线 12-02 的真实日报
LLM   tests/fakeanth 的假 SDK：按文章 URL 回放真实录制的响应（这一天里 3 篇有录制，其余返回一条通用的新闻响应）
沙箱  MUSIC_RECORD_ROOT 指向临时仓库（带本地 bare origin）；HOME 也指过去，够不到真实的看板数据库；
      锁文件也在沙箱里，不会挡住生产的那一把。

覆盖旧 tests/test_incremental.py 的全部场景（空尾巴、晚到的 Camofox 文件、URL 变体、全挂、失败重试、
旧格式迁移），外加 v2 新增的：合集页合并、跨日台账跳过、日报必须进仓库且不产生 json（台账在本地库里）、空报告保护。

这一天的真实数字（下面的断言用）：接入 361 篇文章；12-02 的日报已推过其中 5 篇；351 篇需要调 LLM；
有真实录制的 3 篇（A Closer Listen 年度榜单 10 张、ProgArchives 1 张、Avant Music News 新闻 0 张）→ 11 张发行。
"""
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

from conftest import FIX, REPO

DATE = "2026-12-04"
SUB = Path("2026/12") / DATE
DAY = FIX / f"day_{DATE}"
OLD_REPORT = FIX / "recommend" / "2026" / "12" / "2026-12-02.md"       # 旧管线 12-02 的真实日报
LEGACY_V1 = DAY / "legacy_processed_v1_sample.json"
POD = "point_of_departure_reviews.json"
POD_URL = "https://pointofdeparture.org/PoD96/PoD96MoreMoments2.html"
ACL_URL = "https://acloserlisten.com/2026/12/04/acl-2026-the-happiest-music-of-the-year/"
STAN_URL = ("https://www.allaboutjazz.com/the-sound-in-san-francisco-live-at-keystone-korner-"
            "stan-getz-resonance-records")                                             # 同上
SOURCES = ("rss_merged.json", "html_reviews.json", "boomkat_reviews.json", "jazztokyo_reviews.json",
           "musicircus_reviews.json", "progressor_reviews.json", "sea_of_tranquility_reviews.json")
ARTICLES, HISTORY, NEED_LLM, RELEASES = 361, 5, 351, 11
POD_ARTICLES = 7                       # 11 条产物 → 7 个 URL（其中 5 条共用一个合集页）

sys.path.insert(0, str(REPO / "bin"))
from rec_ingest import build_articles  # noqa: E402
from rec_ledger import build_ledger, db_path, import_markdown  # noqa: E402
from rec_text import chunk_text  # noqa: E402


def sh(cmd, cwd, env=None, check=True, timeout=900):
    return subprocess.run([str(c) for c in cmd], cwd=str(cwd), env=env, check=check, text=True,
                          capture_output=True, timeout=timeout)


def headings(text: str) -> list[str]:
    return re.findall(r"^### (.+)$", text, re.M)


def repeat_lines(md: str) -> list[str]:
    """'此前已推荐过' 栏目里的条目。"""
    m = re.search(r"^## 🔁 此前已推荐过\n(.*?)(?=^---|\Z)", md, re.M | re.S)
    return re.findall(r"^- (.+?) — 今天 .+?评 (\d+)/10", m.group(1), re.M) if m else []


def expected_chunks(date_dir: Path) -> int:
    """这个日期目录里需要调 LLM 的次数（每个正文块一次），用接入层自己的口径算。"""
    ledger = build_ledger(date_dir.parents[2], date(2026, 12, 4))
    n = 0
    for a in build_articles(date_dir)["articles"]:
        if ledger.seen_url(a["url"]) or a["prefilter"] or a["text_chars"] < 60:
            continue
        n += len(chunk_text(a["text"]))
    return n


class Sandbox:
    def __init__(self, tmp: Path, *, with_pod=True, only=None):
        self.root = tmp / "repo"
        self.origin = tmp / "origin.git"
        self.home = tmp / "home"
        self.log = tmp / "calls.log"
        self.root.mkdir()
        self.home.mkdir()
        ignore = REPO / ".gitignore"
        (self.root / ".gitignore").write_text(ignore.read_text(encoding="utf-8") if ignore.exists() else "/20*/\n")
        rec = self.root / "recommend" / "2026" / "12"
        rec.mkdir(parents=True)
        shutil.copy(OLD_REPORT, rec / OLD_REPORT.name)
        self._git(["init", "-q", "--bare", self.origin], tmp)
        for c in (["init", "-q", "-b", "main"], ["config", "user.email", "t@t"], ["config", "user.name", "test"],
                  ["add", "-A"], ["commit", "-qm", "init"], ["remote", "add", "origin", self.origin],
                  ["push", "-q", "origin", "main"]):
            self._git(c, self.root)
        # 旧日报一次性转换进本地台账库（生产上是 python3 bin/rec_ledger.py --import）；管线平时只读库
        assert import_markdown(self.root, date(2026, 12, 5)) == [OLD_REPORT.stem]
        self.dd = self.root / SUB
        self.dd.mkdir(parents=True)
        for name in only or SOURCES + ((POD,) if with_pod else ()):
            shutil.copy(DAY / name, self.dd / name)

    def _git(self, args, cwd):
        return sh(["git", *args], cwd)

    def env(self, mode="recorded", **extra):
        e = dict(os.environ)
        e.update(MUSIC_RECORD_ROOT=str(self.root), HOME=str(self.home), MINIMAX_CN_API_KEY="fake",
                 FAKE_ANTHROPIC_LOG=str(self.log), FAKE_ANTHROPIC_MODE=mode,
                 PYTHONPATH=str(REPO / "tests" / "fakeanth"), **extra)
        return e

    # ── 运行 ─────────────────────────────────────────────
    def full(self, *extra, mode="recorded", **envextra):
        """extra 是 daily_pipeline.py 的参数（--skip-push / --skip-score …）。"""
        return sh([sys.executable, REPO / "bin" / "daily_pipeline.py", "--date", DATE,
                   "--skip-scrape", "--skip-swarm", *extra], self.root, self.env(mode, **envextra), check=False)

    def watchdog(self, mode="recorded"):
        # 🚨 硬性保护：--if-needed 发现沙箱里没有 rss_merged.json，就会按"补货"逻辑真的去抓
        # 全部站点（RSS + 17 个 HTML 站 + Camofox）。2026-12-04 踩过：一个只放了单个来源文件的沙箱
        # 让测试对真实网站抓了 9 分钟。要跑 watchdog，沙箱必须有完整的来源文件。
        assert (self.dd / "rss_merged.json").exists(), "这个沙箱不能跑 watchdog：没有 rss_merged.json 会触发真实抓取"
        time.sleep(1.1)                                   # 尾巴文件的 mtime 要晚于 processed.json
        return sh([sys.executable, REPO / "bin" / "daily_watchdog.py", "--date", DATE], self.root,
                  self.env(mode), check=False)

    def touch_tail(self, name, items=None):
        """Camofox 站晚到的结果文件。items=None 表示把真实的那个文件拷过来。"""
        time.sleep(1.1)
        if items is None:
            shutil.copy(DAY / name, self.dd / name)
        else:
            (self.dd / name).write_text(json.dumps({"meta": {"total": len(items)}, "items": items},
                                                   ensure_ascii=False))

    # ── 观察 ─────────────────────────────────────────────
    def calls(self) -> list[dict]:
        if not self.log.exists():
            return []
        return [json.loads(x) for x in self.log.read_text(encoding="utf-8").splitlines() if x.strip()]

    def reset_calls(self):
        self.log.write_text("", encoding="utf-8")

    def processed(self) -> dict:
        return json.loads((self.dd / "processed.json").read_text(encoding="utf-8"))

    def report_path(self) -> Path:
        return self.root / "recommend" / "2026" / "12" / f"{DATE}.md"

    def sidecar_path(self) -> Path:
        return self.report_path().with_suffix(".json")

    def origin_commits(self) -> int:
        return int(self._git(["rev-list", "--count", "main"], self.origin).stdout.strip())

    def origin_tree(self) -> list[str]:
        return self._git(["ls-tree", "-r", "--name-only", "origin/main"], self.root).stdout.split()


def assert_done(r, pushed=True):
    assert r.returncode == 0, r.stdout + r.stderr
    m = re.search(rf"^DONE {DATE} raw=(\d+) kept=(\d+) pushed=(\w+) report=(.+)$", r.stdout, re.M)
    assert m, r.stdout + r.stderr
    assert m.group(3) == str(pushed)
    return {"raw": int(m.group(1)), "kept": int(m.group(2)), "report": m.group(4)}


def items_of(path: Path) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))["items"]


def db_release_rows(sb, day: str) -> int:
    """本地台账库里某一天的发行 / 提及行数（数真实对象，不数日志行）。"""
    con = sqlite3.connect(db_path(sb.root))
    try:
        return con.execute("SELECT COUNT(*) FROM ledger_releases WHERE date = ?", (day,)).fetchone()[0]
    finally:
        con.close()


def recorded(sb) -> set[str]:
    """本地台账库里记了哪些日期。"""
    con = sqlite3.connect(db_path(sb.root))
    try:
        return {d for (d,) in con.execute("SELECT date FROM ledger_days")}
    finally:
        con.close()


# ── 全量 ───────────────────────────────────────────────────


def test_full_run_on_the_real_day(tmp_path):
    """2026-12-04 的真实抓取产物 → 一份 v2 日报，推到 origin；不产生 json，台账记进本地库。"""
    sb = Sandbox(tmp_path)
    r = sb.full()
    got = assert_done(r)
    proc = sb.processed()
    meta, arts = proc["meta"], proc["articles"]
    assert meta["schema"] == 2 and (got["raw"], len(arts)) == (ARTICLES - HISTORY,) * 2
    assert meta["history_dropped"] == HISTORY and meta["error_keys"] == [] and meta["partial_keys"] == []

    ingested = build_articles(sb.dd)["articles"]
    ledger = build_ledger(sb.root, date(2026, 12, 4))
    history = [a for a in ingested if ledger.seen_url(a["url"])]
    fresh = [a for a in ingested if not ledger.seen_url(a["url"])]
    assert len(ingested) == ARTICLES and len(history) == HISTORY
    assert {a["url"] for a in arts.values()} == {a["url"] for a in fresh}

    # 跨日去重：12-02 的日报已经推过的文章不再调 LLM、不再入账
    pushed_before = {a["url"] for a in history}
    assert STAN_URL in pushed_before and STAN_URL in {a["url"] for a in ingested}
    calls = sb.calls()
    assert not pushed_before & {c["url"] for c in calls}
    # 每个"要调 LLM 的文章"恰好按正文块数调了那么多次；广告和只有标题的不调
    need = [a for a in fresh if not a["prefilter"] and a["text_chars"] >= 60]
    assert len(need) == NEED_LLM and len(calls) == expected_chunks(sb.dd)
    assert {c["url"] for c in calls} == {a["url"] for a in need} == {a["url"] for a in arts.values() if a["calls"]}
    assert sum(a["calls"] for a in arts.values()) == len(calls)
    for a in arts.values():
        if a["kind"] in ("spam", "title_only"):
            assert a["calls"] == 0, a
        else:
            assert a["calls"] >= 1 and a["error"] is None and a["kind"], a
    assert sum(1 for a in arts.values() if a["kind"] == "title_only") == ARTICLES - HISTORY - NEED_LLM

    # 有真实录制的 3 篇：年度榜单拆成 10 张、ProgArchives 一张、厂牌新片预告是新闻（0 张）
    by_url = {a["url"]: a for a in arts.values()}
    acl = by_url[ACL_URL]
    assert acl["kind"] == "multi_review" and len(acl["releases"]) == 10
    assert by_url["https://avantmusicnews.com/2026/12/03/new-and-forthcoming-releases-from-intakt-records/"]["kind"] == "news"
    assert sum(len(a["releases"]) for a in arts.values()) == RELEASES
    # 其余文章在假 SDK 下只能拿到通用响应：不可能产出发行
    assert {u for u, a in by_url.items() if a["releases"]} <= {
        json.loads(p.read_text(encoding="utf-8"))["url"] for p in (FIX / "llm").glob("*.json")}
    # 合集页（5 条共用一个 URL）在接入层并成一篇，每段的"艺人 — 专辑"都在正文里
    assert sum(1 for a in arts.values() if a["url"] == POD_URL) == 1
    pod = next(a for a in ingested if a["url"] == POD_URL)
    assert "Ran Blake + Dominique Eade — Roots & Byways" in pod["text"] and "Marion Brown — Live in Europe" in pod["text"]
    assert (pod["hint_artist"], pod["hint_album"]) == ("", "")      # 一篇里有好几张，不拿其中一个当线索
    # 旧抓取器的每条一个 site_id（sot_review_<id>）被归回一个站
    assert "sea_of_tranquility" in {a["site_id"] for a in arts.values()}
    assert not any(a["site_id"].startswith("sot_review") for a in arts.values())

    md = sb.report_path().read_text(encoding="utf-8")
    hs = headings(md)
    assert all(" — " in h for h in hs) and len(hs) == got["kept"]
    assert got["kept"] + len(repeat_lines(md)) == RELEASES
    assert "Seasons — Ai Yamamoto" in hs and "ACL 2026 ~ The Happiest Music of the Year" not in hs
    assert f"共整理 {ARTICLES - HISTORY} 篇文章" in md and f"另有 {HISTORY} 篇是此前已处理过的文章" in md
    assert "⚠ 未完成" not in md and "📰 资讯与专题" in md
    # GitHub 上只放日报，json 不再生成；push 成功后当天的结构化身份记进本地台账库（不进仓库）
    assert str(sb.report_path().relative_to(sb.root)) in set(sb.origin_tree())
    assert not sb.sidecar_path().exists() and "台账库已记入 2026-12-04" in r.stdout
    # 台账库里是当天的全部发行（进主列表的 + 此前推过的 + 低分的）
    assert db_release_rows(sb, DATE) == len(hs) + len(repeat_lines(md)) == RELEASES


# ── watchdog / 增量 ────────────────────────────────────────


def test_empty_tail_makes_no_calls_and_no_commit(tmp_path):
    sb = Sandbox(tmp_path)
    assert_done(sb.full())
    sb.reset_calls()
    commits, rep0 = sb.origin_commits(), sb.report_path().read_bytes()
    proc0 = sb.processed()["articles"]
    sb.touch_tail("jazztokyo_reviews.json", [])            # JazzTokyo 月刊 0 条是正常结果
    r = sb.watchdog()
    assert "INCREMENTAL 2026-12-04 status=noop" in r.stdout, r.stdout + r.stderr
    assert sb.calls() == [] and sb.origin_commits() == commits
    assert sb.report_path().read_bytes() == rep0 and sb.processed()["articles"] == proc0


def test_late_camofox_file_triggers_incremental_and_freezes_earlier_results(tmp_path):
    """Point of Departure 是 Camofox 尾巴：出货时文件还没到，晚到之后 watchdog 只补它。"""
    sb = Sandbox(tmp_path, with_pod=False)
    got = assert_done(sb.full())
    assert got["raw"] == ARTICLES - HISTORY - POD_ARTICLES
    before = sb.processed()["articles"]
    assert POD_URL not in {a["url"] for a in before.values()}
    sb.reset_calls()
    commits = sb.origin_commits()
    sb.touch_tail(POD)                                     # 真实的 point_of_departure_reviews.json（11 条）
    r = sb.watchdog()
    assert "INCREMENTAL 2026-12-04 status=updated" in r.stdout, r.stdout + r.stderr
    after = sb.processed()["articles"]
    new = {k: a for k, a in after.items() if k not in before}
    assert len(new) == POD_ARTICLES and {a["url"] for a in new.values()} == {i["url"] for i in items_of(DAY / POD)}
    assert {c["url"] for c in sb.calls()} == {a["url"] for a in new.values()}
    assert all(a == before[k] for k, a in after.items() if k in before)     # 已出的结果一个字都不动
    assert sb.origin_commits() == commits + 1


def test_url_variants_of_pushed_articles_are_not_new(tmp_path):
    sb = Sandbox(tmp_path, with_pod=False)
    assert_done(sb.full())
    sb.reset_calls()
    commits, rep0 = sb.origin_commits(), sb.report_path().read_bytes()
    items = items_of(DAY / "progressor_reviews.json")
    scheme, rest = items[0]["url"].split("://", 1)
    host, _, path = rest.partition("/")
    variants = [dict(items[0], url=f"http://{host.upper()}/{path}"),
                dict(items[1], url=items[1]["url"] + "?utm_source=rss&utm_medium=feed"),
                dict(items[2], url=items[2]["url"] + "/?fbclid=abc123")]
    sb.touch_tail("late_reviews.json", variants)
    r = sb.watchdog()
    assert "status=noop" in r.stdout, r.stdout + r.stderr
    assert sb.calls() == [] and sb.origin_commits() == commits and sb.report_path().read_bytes() == rep0


def test_quota_exhaustion_is_reported_and_retried_on_the_next_run(tmp_path):
    """一部分文章的调用被接口拒绝（真实的 400 原文；provider 级的配额封顶见 test_all_new_articles_failing_keeps_the_report
    和 test_provider_budget）：有录制的 3 篇成功，其余失败。报告照样出货并在脚注写明；
    下一次 watchdog 只重试失败的那几篇。"""
    sb = Sandbox(tmp_path, with_pod=False)
    got = assert_done(sb.full(mode="fail-unrecorded"))
    proc = sb.processed()
    failed = proc["meta"]["error_keys"]
    n_chunks = expected_chunks(sb.dd)
    assert len(failed) == NEED_LLM - POD_ARTICLES - 3
    assert len(sb.calls()) == n_chunks                            # 4xx 不重试：每个块只调一次
    assert all("(2013)" in e for k in failed for e in proc["articles"][k]["errors"])
    md = sb.report_path().read_text(encoding="utf-8")
    assert f"⚠ 未完成：{len(failed)} 篇抽取失败，下次运行自动重试" in md
    assert len(headings(md)) == got["kept"] and got["kept"] + len(repeat_lines(md)) == RELEASES
    ok_before = {k: a for k, a in proc["articles"].items() if k not in failed}

    sb.reset_calls()
    r = sb.watchdog()                                      # 没有新尾巴文件：光凭"有失败文章"也要补货
    assert "retryable=True" in r.stdout and "status=updated" in r.stdout, r.stdout + r.stderr
    assert {c["url"] for c in sb.calls()} == {proc["articles"][k]["url"] for k in failed}
    after = sb.processed()
    assert after["meta"]["error_keys"] == [] and "⚠ 未完成" not in sb.report_path().read_text(encoding="utf-8")
    assert all(after["articles"][k] == a for k, a in ok_before.items())


def test_all_new_articles_failing_keeps_the_report(tmp_path):
    sb = Sandbox(tmp_path, with_pod=False)
    assert_done(sb.full())
    sb.reset_calls()
    commits, rep0 = sb.origin_commits(), sb.report_path().read_bytes()
    settled0 = sb.processed()["articles"]
    sb.touch_tail(POD)
    r = sb.watchdog(mode="quota")
    assert "status=all-failed" in r.stdout, r.stdout + r.stderr
    assert sb.report_path().read_bytes() == rep0 and sb.origin_commits() == commits
    after = sb.processed()
    assert all(after["articles"][k] == a for k, a in settled0.items())
    assert len(after["meta"]["error_keys"]) == POD_ARTICLES


# ── 其他路径 ───────────────────────────────────────────────


def test_skip_score_rerenders_without_calls(tmp_path):
    sb = Sandbox(tmp_path, with_pod=False)
    assert_done(sb.full())
    sb.reset_calls()
    heads0 = headings(sb.report_path().read_text(encoding="utf-8"))
    r = sb.full("--skip-score", "--skip-push")
    assert_done(r, pushed=False)
    assert sb.calls() == [] and headings(sb.report_path().read_text(encoding="utf-8")) == heads0


def test_legacy_processed_json_is_migrated_not_trusted(tmp_path):
    """迁移当天的真实情形：日期目录里躺着旧格式的 processed.json（一个 URL 一条）。不能拿它增量。"""
    sb = Sandbox(tmp_path, with_pod=False)
    shutil.copy(LEGACY_V1, sb.dd / "processed.json")
    r = sb.full()
    got = assert_done(r)
    assert "旧格式" in r.stdout and "processed.v1.json" in r.stdout
    legacy = json.loads((sb.dd / "processed.v1.json").read_text(encoding="utf-8"))
    assert legacy["meta"]["total"] == 96 and legacy["items"][0]["album"] == "ACL 2026 ~ The Happiest Music of the Year"
    assert sb.processed()["meta"]["schema"] == 2 and got["raw"] == ARTICLES - HISTORY - POD_ARTICLES
    # --skip-score 遇到旧格式：报错退出，旧文件原名原样留着
    (sb.dd / "processed.json").unlink()
    shutil.copy(LEGACY_V1, sb.dd / "processed.json")
    (sb.dd / "processed.v1.json").unlink()
    r2 = sb.full("--skip-score", "--skip-push")
    assert r2.returncode != 0 and "--skip-score 需要" in r2.stdout + r2.stderr
    assert (sb.dd / "processed.json").exists() and not (sb.dd / "processed.v1.json").exists()


def _settled(proc: dict) -> int:
    return sum(1 for x in proc["articles"].values()
               if not x.get("error") and x.get("kind") not in ("spam", "title_only"))


def _failed(proc: dict) -> int:
    return sum(1 for x in proc["articles"].values() if x.get("error"))


def test_mostly_failed_v2_run_never_replaces_a_legacy_report(tmp_path):
    """迁移当天的另一种情形：origin 上是 v1 的日报、日期目录里是 v1 的 processed.json，而 LLM 过半失败
    （2026-12-04 MiniMax 配额用尽的真实情形）。残缺的 v2 报告不能盖掉它；重试到不再过半失败才换。"""
    sb = Sandbox(tmp_path, with_pod=False, only=[s for s in SOURCES if s != "html_reviews.json"])
    shutil.copy(FIX / "recommend" / "2026" / "12" / f"{DATE}.md", sb.report_path())   # v1 当天真出的日报
    shutil.copy(LEGACY_V1, sb.dd / "processed.json")
    for c in (["add", "-A"], ["commit", "-qm", "legacy"], ["push", "-q", "origin", "main"]):
        sb._git(c, sb.root)
    legacy, commits = sb.report_path().read_bytes(), sb.origin_commits()
    text = legacy.decode("utf-8")
    claimed = re.search(r"^共整理 (\d+) 条乐评", text, re.M)         # v1 的日报本来是有内容的（真实的 12-04：79 条）
    assert claimed and len(headings(text)) == int(claimed.group(1)) > 50

    r = sb.full(mode="fail-unrecorded")                                # 3 篇有录制 → 成功；其余 429
    assert_done(r, pushed=False)
    assert "还是 v1 的日报" in r.stdout and "保留现有报告" in r.stdout, r.stdout + r.stderr
    assert sb.report_path().read_bytes() == legacy and sb.origin_commits() == commits
    assert (sb.dd / "processed.v1.json").exists()
    assert "2026-12-04" not in recorded(sb)                    # 没 push 的报告不进台账库
    proc = sb.processed()
    assert _settled(proc) == 3 and _failed(proc) > 100

    sb.reset_calls()
    sb.touch_tail("html_reviews.json")
    r = sb.watchdog(mode="fail-unrecorded")                            # 最大的一层晚到；配额仍然 429
    assert "status=degraded" in r.stdout, r.stdout + r.stderr
    assert sb.report_path().read_bytes() == legacy and sb.origin_commits() == commits
    proc2 = sb.processed()
    # 新到的不占 LLM 的预过滤文章拿到了结果 → 是 degraded 而不是 all-failed；需要 LLM 的仍然全军覆没
    fresh = [x for k, x in proc2["articles"].items() if k not in proc["articles"] and not x.get("error")]
    assert fresh and all(x.get("kind") in ("spam", "title_only") for x in fresh), [x.get("kind") for x in fresh]
    assert _settled(proc2) == 3 and _failed(proc2) > _failed(proc)

    sb.reset_calls()
    r = sb.watchdog()                                                  # 配额恢复：失败的全部重试成功
    assert "status=updated" in r.stdout, r.stdout + r.stderr
    md = sb.report_path().read_text(encoding="utf-8")
    assert sb.report_path().read_bytes() != legacy and f"recommend/{SUB}.md" in sb.origin_tree()
    assert not sb.sidecar_path().exists()
    assert "2026-12-04" in recorded(sb)                        # push 成功 → 记进台账库
    assert "⚠ 未完成" not in md and sb.processed()["meta"]["error_keys"] == []


def test_empty_day_never_overwrites_a_pushed_report(tmp_path):
    sb = Sandbox(tmp_path, with_pod=False)
    assert_done(sb.full())
    rep0, commits = sb.report_path().read_bytes(), sb.origin_commits()
    for p in sb.dd.iterdir():
        p.unlink()                                          # 原始数据被清理 / 抓取全挂
    r = sb.full()
    assert r.returncode == 0, r.stdout + r.stderr
    assert "报告已在 origin" in r.stdout and "保留现有报告，不 push" in r.stdout
    assert_done(r, pushed=False)
    assert sb.report_path().read_bytes() == rep0 and sb.origin_commits() == commits


def test_report_blocked_by_gitignore_fails_the_push_loudly(tmp_path):
    """2026-10-20 的真实事故：.gitignore 把日报挡掉。必须失败，不能 push 一个缺了成品的提交。"""
    sb = Sandbox(tmp_path, with_pod=False)
    gi = sb.root / ".gitignore"
    gi.write_text(gi.read_text(encoding="utf-8") + "\nrecommend/**/*.md\n", encoding="utf-8")
    sb._git(["add", ".gitignore"], sb.root)
    sb._git(["commit", "-qm", "bad ignore"], sb.root)
    commits = sb.origin_commits()
    r = sb.full()
    assert r.returncode != 0
    assert "没有进入 git index" in r.stdout + r.stderr and "recommend/2026/12/2026-12-04.md" in r.stdout + r.stderr
    assert sb.origin_commits() == commits and sb.report_path().exists()     # 报告在本地，没 push


def test_no_json_is_written_and_the_ledger_lives_in_a_local_db(tmp_path):
    """json 是一次性的中间产物（用户 2026-12-07）：日报做好就不再有 json。跨日去重的账本是本地 sqlite，
    不进仓库——和 v1 时代的 data/music_archive.db 一样。"""
    sb = Sandbox(tmp_path, with_pod=False)
    assert_done(sb.full())
    tree = set(sb.origin_tree())
    rel_report, rel_db = (str(p.relative_to(sb.root)) for p in (sb.report_path(), db_path(sb.root)))
    assert rel_report in tree and not any(p.startswith("recommend/") and p.endswith(".json") for p in tree)
    assert not sb.sidecar_path().exists()                                  # 根本不生成 json
    assert db_path(sb.root).exists() and rel_db not in tree

    def ignored(rel: str) -> bool:
        return sh(["git", "check-ignore", "-q", rel], sb.root, check=False).returncode == 0

    assert ignored(rel_db) and not ignored(rel_report)                     # 库被忽略，日报没被连带排除
    assert sh(["git", "status", "--porcelain", "--", "data"], sb.root, check=False).stdout.strip() == ""
    # 台账：12-02 的旧日报是转换进库的，这一天的结构化身份是 push 成功后记进去的；都在同一个库里
    s = build_ledger(sb.root, date(2026, 12, 5)).stats()
    assert (s["days"], s["legacy_days"]) == (2, 1)


def test_a_missing_ledger_db_stops_the_run_instead_of_shipping_duplicates(tmp_path):
    """管线只读台账库：库文件不在就停下（不调 LLM、不出报告），并给出重建命令；照命令重装之后照常出货。"""
    sb = Sandbox(tmp_path, with_pod=False)
    db_path(sb.root).unlink()
    r = sb.full()
    assert r.returncode != 0 and "DONE" not in r.stdout
    out = r.stdout + r.stderr
    assert "台账库不在" in out and "rec_ledger.py --import" in out
    assert sb.calls() == [] and sb.report_path().exists() is False
    assert import_markdown(sb.root, date(2026, 12, 5)) == [OLD_REPORT.stem]
    assert_done(sb.full())


def test_legacy_report_is_judged_by_date(tmp_path):
    """v1 / v2 按日期区分（LAST_V1_DAY）：v1 的日报没有任何结构化记录，v2 的在本地台账库里、不进仓库。"""
    sb = Sandbox(tmp_path, with_pod=False)
    for day in ("2026-12-04", "2026-12-06"):                            # origin 上只有日报，台账库是空的
        p = sb.root / "recommend" / "2026" / "12" / f"{day}.md"
        p.write_text(f"# {day}\n", encoding="utf-8")
    for c in (["add", "-A"], ["commit", "-qm", "reports"], ["push", "-q", "origin", "main"]):
        sb._git(c, sb.root)
    code = ("import sys; from datetime import date; import daily_pipeline as dp; "
            "print([dp.legacy_report_on_origin(date.fromisoformat(x)) for x in sys.argv[1:]])")
    env = sb.env()
    env["PYTHONPATH"] = os.pathsep.join([str(REPO / "bin"), str(REPO / "tests" / "fakeanth")])
    r = sh([sys.executable, "-c", code, "2026-12-04", "2026-12-05", "2026-12-06", "2026-12-07"], sb.root, env)
    assert r.stdout.strip() == "[True, False, False, False]", r.stdout + r.stderr


def test_lock_blocks_a_second_run_without_touching_the_production_lock(tmp_path):
    sb = Sandbox(tmp_path, only=("progressor_reviews.json",))
    n_calls = expected_chunks(sb.dd)
    env_a = sb.env(FAKE_ANTHROPIC_SLEEP="1.2")
    run_a = subprocess.Popen([sys.executable, str(REPO / "bin" / "daily_pipeline.py"), "--date", DATE,
                              "--skip-scrape", "--skip-swarm", "--skip-push"], cwd=str(sb.root), env=env_a,
                             text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        for _ in range(100):                                 # 等第一条调用真正开始（它睡在假 SDK 里）
            if sb.calls():
                break
            time.sleep(0.1)
        assert sb.calls(), "run A 没有开始调 LLM"
        r = sb.full()
        assert r.returncode == 0 and "另一条管道正在跑" in r.stdout and "DONE" not in r.stdout
        assert (sb.root / ".pipeline.lock").exists()
    finally:
        out_a, _ = run_a.communicate(timeout=180)
    assert f"DONE {DATE}" in out_a and run_a.returncode == 0, out_a
    assert len(sb.calls()) == n_calls                       # 只有 A 在调


def test_sandbox_watchdog_never_sweeps_the_kanban(tmp_path):
    """出货路径（非 --if-needed）本来就不碰看板；沙箱里连 --if-needed 也不碰。"""
    sb = Sandbox(tmp_path, with_pod=False)
    assert_done(sb.full("--skip-push"), pushed=False)      # 沙箱里没有归档文件：成品照样能进 index
    r = sb.watchdog()
    assert "测试沙箱模式，跳过看板清理" in r.stdout and "kanban sweep" not in r.stdout


def test_prune_spans_year_dirs_and_leaves_recent_data(tmp_path, monkeypatch):
    """原始数据按 YYYY/MM/YYYY-MM-DD 存放：年份目录不写死，跨年照样清；recommend/ 永远不碰。"""
    import prune_raw_data as prune

    for rel in ("2026/11/2026-11-28", "2026/12/2026-12-01", "2026/12/2026-12-30", "2027/01/2027-01-01",
                "2027/01/2027-01-02", "recommend/2027/01", "2026/12/not-a-date", "2027/13/2027-13-40"):
        d = tmp_path / rel
        d.mkdir(parents=True, exist_ok=True)
        (d / "rss_merged.json").write_text("{}")
    monkeypatch.setattr(prune, "ROOT", tmp_path)
    doomed, kept_bytes = prune.collect(keep_days=3, ref=date(2027, 1, 2))
    assert sorted(p.relative_to(tmp_path).as_posix() for _, p, _ in doomed) == [
        "2026/11/2026-11-28", "2026/12/2026-12-01", "2026/12/2026-12-30"]
    assert [p.name for p in prune.year_dirs()] == ["2026", "2027"]
    assert kept_bytes == 4                                  # 2027-01-01、01-02 和两个不合格目录里的空 JSON（各 2 字节）
