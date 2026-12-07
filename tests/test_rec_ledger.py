"""rec_ledger 的测试。输入是旧管线产出的真实日报原件（tests/fixtures/recommend/2026/12/），
以及由真实 LLM 录制响应渲染出的 v2 当天视图（记进本地台账库 data/music_ledger.db）。"""
import re
import sqlite3
from datetime import date

from conftest import FIX, REC
from rec_ledger import Ledger, build_ledger, db_path, record_day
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


def test_real_reports_are_parsed_completely():
    """两份真实日报（12-02 102 条、12-04 79 条）的每一条标题、评分、来源、URL 都要进台账。"""
    led = build_ledger(FIX, date(2026, 12, 5))
    s = led.stats()
    assert (s["days"], s["legacy_days"], s["db_days"]) == (2, 2, 0)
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


def test_real_cross_day_repeat_with_two_different_urls():
    """真实日报：All About Jazz 的 Stan Getz 唱片 12-02 推过（7/10），12-04 又推了一次（6/10）。
    两次的 URL 不一样（第二次带 __2773 后缀），URL 级去重拦不住；旧标题里艺人还带着 "By "。"""
    led = build_ledger(FIX, date(2026, 12, 5))
    p = led.prior("Stan Getz", STAN_GETZ)
    assert p is not None and (p.first_date, p.last_date) == ("2026-12-02", "2026-12-04")
    assert (p.best_score, p.last_score, p.last_role) == (7, 6, "primary")
    assert p.sources == ["All About Jazz"] and len(p.urls) == 2 and p.legacy
    # 同名不同艺人不算
    assert led.prior("John Coltrane", STAN_GETZ) is None
    # 算 12-04 这一天时，只看得到 12-02 及更早的
    led2 = build_ledger(FIX, date(2026, 12, 4))
    p2 = led2.prior("Stan Getz", STAN_GETZ)
    assert (p2.first_date, p2.last_date, p2.last_score) == ("2026-12-02", "2026-12-02", 7)
    assert led2.seen_url("https://www.allaboutjazz.com/the-sound-in-san-francisco-live-at-keystone-korner-stan-getz-resonance-records")
    assert not led2.seen_url("https://www.allaboutjazz.com/the-sound-in-san-francisco-live-at-keystone-korner-stan-getz-resonance-records__2773")
    assert led.seen_url("https://www.allaboutjazz.com/the-sound-in-san-francisco-live-at-keystone-korner-stan-getz-resonance-records__2773/")
    assert not led.seen_url("https://example.com/never-pushed")


def test_unsplit_legacy_heading_is_matched_by_its_words():
    """真实日报 12-02：'### Harold Budd :: La Bella Vista'——旧管线没拆出艺人，整行当专辑名。
    v2 抽出 (Harold Budd, La Bella Vista) 时要认得出这是同一张。"""
    led = build_ledger(FIX, date(2026, 12, 5))
    p = led.prior("Harold Budd", "La Bella Vista")
    assert p.first_date == "2026-12-02" and p.legacy and p.best_score == 7
    assert p.sources == ["Aquarium Drunkard"] and p.artist == "" and p.album == "Harold Budd :: La Bella Vista"
    # 12-04 日报里被当成一张"专辑"的合集标题，不会和 v2 从里面拆出来的任何一张撞上
    assert led.prior("Ai Yamamoto", "Seasons") is None
    assert led.prior("Rone", "Megaptera") is None
    assert led.prior("", "") is None


def test_recorded_v2_day_carries_identity_role_and_score(tmp_path, processed_v2):
    """v2 的日报 push 成功后记进本地台账库（不进仓库）：台账直接读身份键、角色、分数，不用再从
    markdown 标题行猜。日报目录里只有 markdown，没有 json。"""
    day = assemble_day(processed_v2)
    publish(tmp_path, day)
    assert db_path(tmp_path).exists()
    assert [p.name for p in (tmp_path / "recommend" / "2026" / "12").iterdir()] == ["2026-12-04.md"]
    led = build_ledger(tmp_path, date(2026, 12, 5))
    s = led.stats()
    assert (s["days"], s["legacy_days"], s["db_days"], s["picks"], s["legacy_picks"]) == (
        1, 0, 1, day["stats"]["releases"], 0)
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


def test_recorded_days_win_over_their_markdown_and_old_days_still_parse(tmp_path, processed_v2):
    """过渡期：旧日报（markdown）和记在库里的 v2 日子同时存在，台账要把两边都算上；
    同一天两边都有时以库为准——那天的 markdown 不再解析。"""
    import shutil
    shutil.copytree(REC, tmp_path / "recommend")             # 12-02、12-04 的 v1 日报
    day = assemble_day(processed_v2)
    publish(tmp_path, day)                                   # 12-04 换成 v2 并 push：覆盖 markdown、记进库
    led = build_ledger(tmp_path, date(2026, 12, 5))
    assert (led.stats()["days"], led.stats()["legacy_days"], led.stats()["db_days"]) == (2, 1, 1)
    # 旧日报里的（没拆艺人）和库里的（身份键）都对得上
    assert led.prior("Harold Budd", "La Bella Vista").first_date == "2026-12-02"
    assert led.prior("Ai Yamamoto", "Seasons").first_date == "2026-12-04"
    # 12-04 换成 v2 之后以库为准：v1 那份 markdown 里 12-04 的内容不再算数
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
    """同一张碟先出现在旧日报里、后来又被评过（库里有记录的日子）：必须按日期重放，"最近一次"才是新的那次，
    "旧日报"标记和来源的先后也要和旧实现一致。2026-12-07 上线时实测 195 天里有 14 张碟在这里对不上。"""
    import shutil
    shutil.copytree(REC, tmp_path / "recommend")             # 真实日报：Stan Getz 12-02（7/10）、12-04（6/10）各推过一次
    record_day(tmp_path, {"date": "2026-12-05", "releases": [
        {"artist": "Stan Getz", "album": STAN_GETZ, "score": 6, "source": "Boomkat", "url": "https://new/1"}]})
    led = build_ledger(tmp_path, date(2026, 12, 6))
    assert (led.stats()["days"], led.stats()["legacy_days"], led.stats()["db_days"]) == (3, 2, 1)
    p = led.prior("Stan Getz", STAN_GETZ)
    assert (p.first_date, p.last_date, p.best_score, p.last_score, p.last_role) == (
        "2026-12-02", "2026-12-05", 7, 6, "primary")
    assert p.legacy and p.sources == ["All About Jazz", "Boomkat"]
    assert p.urls == ["https://www.allaboutjazz.com/the-sound-in-san-francisco-live-at-keystone-korner-stan-getz-resonance-records",
                      "https://www.allaboutjazz.com/the-sound-in-san-francisco-live-at-keystone-korner-stan-getz-resonance-records__2773",
                      "https://new/1"]                                      # 来源与 URL 按（日期）先后
    assert led.seen_url("https://new/1")


def test_unreadable_or_undated_files_do_not_break_the_ledger(tmp_path):
    rec = tmp_path / "recommend" / "2026" / "12"
    rec.mkdir(parents=True)
    (rec / "README.md").write_text("# 说明\n", encoding="utf-8")
    (rec / "2026-12-03.md").write_text(
        "# 🎵 每日音乐推荐 — 2026-12-03\n\n### Mere Mortals — Floating Points\n**评分**: 8/10  ⭐⭐⭐⭐\n"
        "**来源**: [Boomkat](https://boomkat.com/products/mere-mortals)\n", encoding="utf-8")
    (tmp_path / "recommend" / "notes.txt").write_text("x", encoding="utf-8")
    (tmp_path / "recommend" / "2026-12-01.json").write_text("{not json", encoding="utf-8")   # 别的文件不看
    logs = []
    led = build_ledger(tmp_path, date(2026, 12, 4), log=logs.append)
    assert (led.stats()["days"], led.stats()["legacy_days"]) == (1, 1)
    p = led.prior("Floating Points", "Mere Mortals")
    assert (p.album, p.artist, p.best_score, p.sources) == ("Mere Mortals", "Floating Points", 8, ["Boomkat"])
    assert led.seen_url("https://boomkat.com/products/mere-mortals")


def test_corrupt_ledger_db_falls_back_to_markdown_and_is_rebuilt(tmp_path):
    """库文件坏了：这一次按日报 markdown 重建并说明，不中断；下一次入账时把坏文件挪到一旁重建。"""
    rec = tmp_path / "recommend" / "2026" / "12"
    rec.mkdir(parents=True)
    (rec / "2026-12-03.md").write_text(
        "# 🎵 每日音乐推荐 — 2026-12-03\n\n### Mere Mortals — Floating Points\n**评分**: 8/10  ⭐⭐⭐⭐\n"
        "**来源**: [Boomkat](https://boomkat.com/products/mere-mortals)\n", encoding="utf-8")
    (tmp_path / "data").mkdir()
    db_path(tmp_path).write_text("这不是一个 sqlite 文件", encoding="utf-8")
    logs = []
    led = build_ledger(tmp_path, date(2026, 12, 4), log=logs.append)
    assert (led.stats()["days"], led.stats()["legacy_days"], led.stats()["db_days"]) == (1, 1, 0)
    assert any("台账库读不出来" in x for x in logs)
    assert led.prior("Floating Points", "Mere Mortals").legacy

    record_day(tmp_path, {"date": "2026-12-04", "releases": [
        {"artist": "Rone", "album": "Megaptera", "score": 8, "url": "https://a/1"}]})
    names = sorted(p.name for p in (tmp_path / "data").iterdir())
    assert "music_ledger.db" in names and len(names) == 2
    assert any(n.startswith("music_ledger.db.corrupt-") for n in names)      # 坏文件挪到一旁，没有删
    led2 = build_ledger(tmp_path, date(2026, 12, 5))
    assert (led2.stats()["days"], led2.stats()["legacy_days"], led2.stats()["db_days"]) == (2, 1, 1)
    assert led2.prior("Rone", "Megaptera").first_date == "2026-12-04" and not led2.prior("Rone", "Megaptera").legacy
    assert led2.prior("Floating Points", "Mere Mortals").legacy                  # 12-03 仍然来自 markdown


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
