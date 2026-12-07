"""rec_ledger 的测试。输入是旧管线产出的真实日报原件（tests/fixtures/recommend/2026/12/）——每条标题转换成
本地台账库 data/music_ledger.db 里的一行，以及由真实 LLM 录制响应渲染出的 v2 当天视图（push 成功后入账）。"""
import re
import shutil
import sqlite3
from datetime import date

import pytest

from conftest import REC
from rec_ledger import Ledger, build_ledger, db_path, import_markdown, record_day
from rec_render import assemble_day, render_markdown
from url_norm import normalize_url

URL_RE = re.compile(r"\*\*来源\*\*: \[[^\]]*\]\(([^)]+)\)")
STAN_GETZ = "The Sound in San Francisco: Live at Keystone Korner"


def real_reports():
    return sorted(REC.glob("**/*.md"))


def publish(tmp_path, day: dict) -> None:
    """模拟一次 push 成功的运行：日报 markdown 落到 recommend/，结构化身份记进本地台账库。"""
    rec = tmp_path / "recommend" / day["date"][:4] / day["date"][5:7]
    rec.mkdir(parents=True, exist_ok=True)
    (rec / f"{day['date']}.md").write_text(render_markdown(day), encoding="utf-8")
    record_day(tmp_path, day)


def write_report(tmp_path, d: str, body: str) -> None:
    rec = tmp_path / "recommend" / d[:4] / d[5:7]
    rec.mkdir(parents=True, exist_ok=True)
    (rec / f"{d}.md").write_text(f"# 🎵 每日音乐推荐 — {d}\n\n{body}", encoding="utf-8")


MERTE_MORTALS = ("### Mere Mortals — Floating Points\n**评分**: 8/10  ⭐⭐⭐⭐\n"
                 "**来源**: [Boomkat](https://boomkat.com/products/mere-mortals)\n")


def rows_in(tmp_path, table: str = "ledger_releases") -> int:
    con = sqlite3.connect(db_path(tmp_path))
    try:
        return con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        con.close()


# ── 旧日报 → 库 ──────────────────────────────────────────────


def test_conversion_turns_every_old_entry_into_a_row_and_runs_once(tmp_path):
    """一次性转换：两份真实日报（12-02 102 条、12-04 79 条）的每一条标题各成一行；再转一次什么都不做。"""
    shutil.copytree(REC, tmp_path / "recommend")
    texts = [p.read_text(encoding="utf-8") for p in real_reports()]
    heads = sum(len(re.findall(r"^### (.+)$", t, re.M)) for t in texts)
    n_urls = len({normalize_url(u) for t in texts for u in URL_RE.findall(t)})
    assert import_markdown(tmp_path, date(2026, 12, 5)) == ["2026-12-02", "2026-12-04"]
    assert rows_in(tmp_path) == heads == 102 + 79 and rows_in(tmp_path, "ledger_urls") == n_urls
    assert import_markdown(tmp_path, date(2026, 12, 5)) == [] and rows_in(tmp_path) == heads
    # 转换之后开跑只读库：把日报全部拿走，台账一个字都不变
    before = build_ledger(tmp_path, date(2026, 12, 5)).stats()
    shutil.rmtree(tmp_path / "recommend")
    assert build_ledger(tmp_path, date(2026, 12, 5)).stats() == before
    assert (before["days"], before["legacy_days"], before["picks"], before["urls"]) == (2, 2, heads - 2, n_urls)


def test_real_reports_are_parsed_completely(legacy_root):
    """转换后的每一行：标题、评分、来源、URL 都在。"""
    led = build_ledger(legacy_root, date(2026, 12, 5))
    s = led.stats()
    assert (s["days"], s["legacy_days"]) == (2, 2)
    files = real_reports()
    heads = sum(len(re.findall(r"^### (.+)$", p.read_text(encoding="utf-8"), re.M)) for p in files)
    assert heads == 102 + 79
    urls = set()
    for p in files:
        urls |= {normalize_url(u) for u in URL_RE.findall(p.read_text(encoding="utf-8"))}
    assert led.urls == urls                                   # 每一条的来源链接都在
    # 真实数据里的两处重复：ProgArchives 同一天对 CREDO 的两篇乐评被当成两张专辑各列了一遍；
    # Stan Getz 那张 12-02、12-04 各推了一次。所以 181 个标题是 179 张碟。
    credo = led.prior("CREDO", "We The Disconnected (Neo-Prog, 2026)")
    assert credo.first_date == credo.last_date == "2026-12-02" and len(credo.urls) == 2
    assert credo.urls == ["https://www.progarchives.com/review.asp?id=3333750", "https://www.progarchives.com/review.asp?id=3333827"]
    assert s["picks"] == heads - 2 == s["legacy_picks"]
    assert all(p.best_score is not None and p.sources for p in led.picks.values())


def test_real_cross_day_repeat_with_two_different_urls(legacy_root):
    """真实日报：All About Jazz 的 Stan Getz 唱片 12-02 推过（7/10），12-04 又推了一次（6/10）。
    两次的 URL 不一样（第二次带 __2773 后缀），URL 级去重拦不住；旧标题里艺人还带着 "By "。"""
    led = build_ledger(legacy_root, date(2026, 12, 5))
    p = led.prior("Stan Getz", STAN_GETZ)
    assert p is not None and (p.first_date, p.last_date) == ("2026-12-02", "2026-12-04")
    assert (p.best_score, p.last_score, p.last_role) == (7, 6, "primary")
    assert p.sources == ["All About Jazz"] and len(p.urls) == 2 and p.legacy
    # 同名不同艺人不算
    assert led.prior("John Coltrane", STAN_GETZ) is None
    # 算 12-04 这一天时，只看得到 12-02 及更早的
    led2 = build_ledger(legacy_root, date(2026, 12, 4))
    p2 = led2.prior("Stan Getz", STAN_GETZ)
    assert (p2.first_date, p2.last_date, p2.last_score) == ("2026-12-02", "2026-12-02", 7)
    assert led2.seen_url("https://www.allaboutjazz.com/the-sound-in-san-francisco-live-at-keystone-korner-stan-getz-resonance-records")
    assert not led2.seen_url("https://www.allaboutjazz.com/the-sound-in-san-francisco-live-at-keystone-korner-stan-getz-resonance-records__2773")
    assert led.seen_url("https://www.allaboutjazz.com/the-sound-in-san-francisco-live-at-keystone-korner-stan-getz-resonance-records__2773/")
    assert not led.seen_url("https://example.com/never-pushed")


def test_unsplit_legacy_heading_is_matched_by_its_words(legacy_root):
    """真实日报 12-02：'### Harold Budd :: La Bella Vista'——旧管线没拆出艺人，整行当专辑名。
    这一行原样存进库；v2 抽出 (Harold Budd, La Bella Vista) 时要认得出这是同一张。"""
    led = build_ledger(legacy_root, date(2026, 12, 5))
    p = led.prior("Harold Budd", "La Bella Vista")
    assert p.first_date == "2026-12-02" and p.legacy and p.best_score == 7
    assert p.sources == ["Aquarium Drunkard"] and p.artist == "" and p.album == "Harold Budd :: La Bella Vista"
    con = sqlite3.connect(db_path(legacy_root))
    row = con.execute("SELECT artist, album, legacy, title_raw FROM ledger_releases WHERE album LIKE 'Harold Budd%'").fetchone()
    con.close()
    assert row == ("", "Harold Budd :: La Bella Vista", 1, "Harold Budd :: La Bella Vista")
    # 12-04 日报里被当成一张"专辑"的合集标题，不会和 v2 从里面拆出来的任何一张撞上
    assert led.prior("Ai Yamamoto", "Seasons") is None
    assert led.prior("Rone", "Megaptera") is None
    assert led.prior("", "") is None


# ── v2 入账 ─────────────────────────────────────────────────


def test_recorded_v2_day_carries_identity_role_and_score(tmp_path, processed_v2):
    """v2 的日报 push 成功后记进本地台账库（不进仓库）：台账直接读身份键、角色、分数。
    日报目录里只有 markdown，没有 json。"""
    day = assemble_day(processed_v2)
    publish(tmp_path, day)
    assert db_path(tmp_path).exists()
    assert [p.name for p in (tmp_path / "recommend" / "2026" / "12").iterdir()] == ["2026-12-04.md"]
    led = build_ledger(tmp_path, date(2026, 12, 5))
    s = led.stats()
    assert (s["days"], s["legacy_days"], s["picks"], s["legacy_picks"]) == (1, 0, day["stats"]["releases"], 0)
    p = led.prior("Ai Yamamoto", "Seasons")
    assert (p.last_role, p.last_score, p.sources, p.first_date) == ("primary", 8, ["A Closer Listen"], "2026-12-04")
    # 同一张碟的另一种写法（真实：the_classic_review 那篇两段的两个专辑名）
    other = led.prior("Ravel, Stravinsky", "Ravel: Daphnis et Chloé – Stravinsky: Le sacre du printemps")
    assert other is not None and other.album == "Daphnis et Chloé / Le sacre du printemps" and other.last_score == 6
    # 文章的 URL 都进了台账（乐评的、新闻的都算）：同一篇下次不再调 LLM
    assert led.seen_url("https://avantmusicnews.com/2026/12/03/new-and-forthcoming-releases-from-intakt-records/")
    assert led.seen_url("https://acloserlisten.com/2026/12/04/acl-2026-the-happiest-music-of-the-year/")
    assert led.seen_url("https://aquariumdrunkard.com/2026/12/02/harold-budd-la-bella-vista/")
    assert not led.seen_url("https://www.allaboutjazz.com/the-sound-in-san-francisco-live-at-keystone-korner-stan-getz-resonance-records")
    # 只算这一天之前的：算 12-04 那天的时候，库里的 12-04 看不到
    assert build_ledger(tmp_path, date(2026, 12, 4)).stats()["days"] == 0


def test_conversion_leaves_days_that_are_already_recorded_alone(tmp_path, processed_v2):
    """12-04 已经换成 v2 并 push（结构化入账）：转换旧日报时跳过这一天，v1 那份 markdown 的内容不进库。"""
    shutil.copytree(REC, tmp_path / "recommend")             # 12-02、12-04 的 v1 日报
    publish(tmp_path, assemble_day(processed_v2))            # 12-04 换成 v2 并 push：覆盖 markdown、记进库
    assert import_markdown(tmp_path, date(2026, 12, 5)) == ["2026-12-02"]
    led = build_ledger(tmp_path, date(2026, 12, 5))
    assert (led.stats()["days"], led.stats()["legacy_days"]) == (2, 1)
    # 旧日报里的（没拆艺人）和库里的（身份键）都对得上
    assert led.prior("Harold Budd", "La Bella Vista").first_date == "2026-12-02"
    assert led.prior("Ai Yamamoto", "Seasons").first_date == "2026-12-04"
    stan = led.prior("Stan Getz", STAN_GETZ)
    assert (stan.first_date, stan.last_date, stan.sources) == ("2026-12-02", "2026-12-02", ["All About Jazz"])
    assert len(stan.urls) == 1


def test_recording_the_same_day_again_replaces_its_rows(tmp_path):
    """补跑 / 增量重写了某一天并 push：那一天的记录整天的换掉，旧版本的条目不残留。"""
    day = {"date": "2026-12-05", "releases": [
        {"artist": "Rone", "album": "Megaptera", "score": 8, "source": "A Closer Listen", "url": "https://a/1"},
        {"artist": "Someone", "album": "Old Thing", "score": 6, "source": "Boomkat", "url": "https://old/1"}],
        "articles": [{"url": "https://n/1"}]}
    assert record_day(tmp_path, day) == 2
    day["releases"][1] = {"artist": "Floating Points", "album": "Mere Mortals", "score": 7, "role": "secondary",
                          "source": "Boomkat", "url": "https://b/1"}
    day["low"] = [{"artist": "Harold Budd", "album": "La Bella Vista", "score": 2, "url": "https://low/1"}]
    assert record_day(tmp_path, day) == 3
    led = build_ledger(tmp_path, date(2026, 12, 6))
    assert led.prior("Someone", "Old Thing") is None and len(led.picks) == 3
    assert led.prior("Floating Points", "Mere Mortals").last_role == "secondary"
    assert led.prior("Harold Budd", "La Bella Vista").last_score == 2        # 低分的也入账：明天它也算"推过"
    assert led.seen_url("https://n/1") and led.seen_url("https://low/1")
    assert not led.seen_url("https://old/1") and not led.seen_url("https://never/1")
    con = sqlite3.connect(db_path(tmp_path))
    assert con.execute("SELECT COUNT(*) FROM ledger_releases").fetchone()[0] == 3
    assert con.execute("SELECT COUNT(*) FROM ledger_days").fetchone()[0] == 1
    con.close()


def test_markdown_days_and_recorded_days_replay_in_date_order(tmp_path):
    """同一张碟先出现在旧日报里、后来又被评过（v2 入账的日子）：必须按日期重放，"最近一次"才是新的那次，
    "旧日报"标记和来源的先后也要和旧实现一致。2026-12-07 上线时实测 195 天里有 14 张碟在这里对不上。"""
    shutil.copytree(REC, tmp_path / "recommend")             # 真实日报：Stan Getz 12-02（7/10）、12-04（6/10）各推过一次
    record_day(tmp_path, {"date": "2026-12-05", "releases": [
        {"artist": "Stan Getz", "album": STAN_GETZ, "score": 6, "source": "Boomkat", "url": "https://new/1"}]})
    assert import_markdown(tmp_path, date(2026, 12, 6)) == ["2026-12-02", "2026-12-04"]
    led = build_ledger(tmp_path, date(2026, 12, 6))
    assert (led.stats()["days"], led.stats()["legacy_days"]) == (3, 2)
    p = led.prior("Stan Getz", STAN_GETZ)
    assert (p.first_date, p.last_date, p.best_score, p.last_score, p.last_role) == (
        "2026-12-02", "2026-12-05", 7, 6, "primary")
    assert p.legacy and p.sources == ["All About Jazz", "Boomkat"]
    assert p.urls == ["https://www.allaboutjazz.com/the-sound-in-san-francisco-live-at-keystone-korner-stan-getz-resonance-records",
                      "https://www.allaboutjazz.com/the-sound-in-san-francisco-live-at-keystone-korner-stan-getz-resonance-records__2773",
                      "https://new/1"]                                      # 来源与 URL 按（日期）先后
    assert led.seen_url("https://new/1")


# ── 库不在 / 库坏了 ──────────────────────────────────────────


def test_a_missing_ledger_db_stops_the_run_and_says_how_to_rebuild(tmp_path):
    """管线只读库：库文件不在就停下，不带着空台账跑（那会让跨日去重整体失效），并给出重建命令。"""
    write_report(tmp_path, "2026-12-03", MERTE_MORTALS)
    with pytest.raises(SystemExit) as e:
        build_ledger(tmp_path, date(2026, 12, 4))
    assert "台账库不在" in str(e.value) and "--import" in str(e.value)
    assert import_markdown(tmp_path, date(2026, 12, 4)) == ["2026-12-03"]       # 照命令做：从日报重装
    p = build_ledger(tmp_path, date(2026, 12, 4)).prior("Floating Points", "Mere Mortals")
    assert (p.album, p.artist, p.best_score, p.sources) == ("Mere Mortals", "Floating Points", 8, ["Boomkat"])


def test_a_broken_ledger_db_is_set_aside_and_rebuilt_by_the_import(tmp_path):
    """库文件坏了（不是合法的 SQLite）：开跑停下并给出命令；--import 把坏文件挪到一旁（不删），按日报重装。"""
    write_report(tmp_path, "2026-12-03", MERTE_MORTALS)
    (tmp_path / "data").mkdir()
    db_path(tmp_path).write_text("这不是一个 sqlite 文件", encoding="utf-8")
    with pytest.raises(SystemExit) as e:
        build_ledger(tmp_path, date(2026, 12, 4))
    assert "台账库读不出来" in str(e.value) and "--import" in str(e.value)
    logs = []
    assert import_markdown(tmp_path, date(2026, 12, 4), log=logs.append) == ["2026-12-03"]
    assert any("挪到" in x for x in logs)
    names = [p.name for p in (tmp_path / "data").iterdir()]
    assert "music_ledger.db" in names and any(n.startswith("music_ledger.db.corrupt-") for n in names)
    led = build_ledger(tmp_path, date(2026, 12, 4))
    assert (led.stats()["days"], led.stats()["legacy_days"]) == (1, 1)
    assert led.seen_url("https://boomkat.com/products/mere-mortals")


def test_the_first_version_of_the_db_is_migrated_in_place(tmp_path):
    """2026-12-07 第一版库没有 kind / legacy / title_raw 三列：读之前原地补上，已有的记录一条不丢。"""
    record_day(tmp_path, {"date": "2026-12-05", "releases": [
        {"artist": "Rone", "album": "Megaptera", "score": 8, "url": "https://a/1"}], "articles": [{"url": "https://n/1"}]})
    con = sqlite3.connect(db_path(tmp_path))
    con.executescript("""
        CREATE TABLE old_days (date TEXT PRIMARY KEY);
        CREATE TABLE old_releases (date TEXT NOT NULL, seq INTEGER NOT NULL, artist TEXT NOT NULL DEFAULT '',
            album TEXT NOT NULL, score INTEGER, role TEXT NOT NULL DEFAULT 'primary', source TEXT, url TEXT,
            PRIMARY KEY (date, seq));
        CREATE TABLE old_urls (date TEXT NOT NULL, url TEXT NOT NULL, PRIMARY KEY (date, url));
        INSERT INTO old_days SELECT date FROM ledger_days;
        INSERT INTO old_releases SELECT date, seq, artist, album, score, role, source, url FROM ledger_releases;
        INSERT INTO old_urls SELECT date, url FROM ledger_urls;
        DROP TABLE ledger_days; DROP TABLE ledger_releases; DROP TABLE ledger_urls;
        ALTER TABLE old_days RENAME TO ledger_days;
        ALTER TABLE old_releases RENAME TO ledger_releases;
        ALTER TABLE old_urls RENAME TO ledger_urls;
    """)
    con.close()
    led = build_ledger(tmp_path, date(2026, 12, 6))
    assert (led.stats()["days"], led.stats()["legacy_days"], led.stats()["picks"]) == (1, 0, 1)
    assert led.prior("Rone", "Megaptera").last_score == 8 and not led.prior("Rone", "Megaptera").legacy
    assert led.seen_url("https://n/1")
    con = sqlite3.connect(db_path(tmp_path))
    assert {r[1] for r in con.execute("PRAGMA table_info(ledger_releases)")} >= {"legacy", "title_raw"}
    assert con.execute("SELECT kind FROM ledger_days").fetchone() == ("v2",)
    con.close()


def test_unreadable_or_undated_files_do_not_break_the_conversion(tmp_path):
    rec = tmp_path / "recommend" / "2026" / "12"
    rec.mkdir(parents=True)
    (rec / "README.md").write_text("# 说明\n", encoding="utf-8")
    write_report(tmp_path, "2026-12-03", MERTE_MORTALS)
    (tmp_path / "recommend" / "notes.txt").write_text("x", encoding="utf-8")
    (rec / "2026-12-01.json").write_text("{not json", encoding="utf-8")       # 别的文件不看
    (rec / "2099-12-31.md").write_text(MERTE_MORTALS, encoding="utf-8")       # 还没到的日子不导
    logs = []
    assert import_markdown(tmp_path, date(2026, 12, 4), log=logs.append) == ["2026-12-03"]
    led = build_ledger(tmp_path, date(2026, 12, 4))
    assert (led.stats()["days"], led.stats()["legacy_days"]) == (1, 1)
    p = led.prior("Floating Points", "Mere Mortals")
    assert (p.album, p.artist, p.best_score, p.sources) == ("Mere Mortals", "Floating Points", 8, ["Boomkat"])
    assert led.seen_url("https://boomkat.com/products/mere-mortals")


def test_ledger_add_merges_the_same_release_across_days():
    """台账条目的累计规则：首末日期、最高分、最近一次的分与角色、来源与 URL 去重。"""
    led = Ledger()
    led.add("2026-11-01", "Stan Getz", STAN_GETZ, score=7, role="primary", source="All About Jazz", url="https://a/1")
    led.add("2026-11-02", "Stan Getz", STAN_GETZ, score=None, role="mention", source="A Closer Listen", url="https://b/1")
    led.add("2026-11-03", "Stan Getz", STAN_GETZ, score=6, role="primary", source="All About Jazz", url="https://a/2")
    p = led.prior("Stan Getz", STAN_GETZ)
    assert (p.first_date, p.last_date, p.best_score) == ("2026-11-01", "2026-11-03", 7)
    assert (p.last_score, p.last_role) == (6, "primary")            # 最近一次是 11-03 的整篇乐评
    assert p.sources == ["All About Jazz", "A Closer Listen"]
    assert p.urls == ["https://a/1", "https://b/1", "https://a/2"]         # 来源与 URL 按首次出现的顺序
    led.add("2026-11-05", "", "", score=1)                           # 没有身份的条目被丢弃
    assert len(led.picks) == 1
