"""rec_render 的测试：用真实录制的 LLM 响应组成 2026-12-04 的 processed.json，再合并 / 抑制 / 渲染。

对照物是同一天的旧日报原件 tests/fixtures/recommend/2026/12/2026-12-04.md：
它的第一个标题是 "### ACL 2026 ~ The Happiest Music of the Year"——整篇合集被当成一张专辑。
"""
import copy
import json
import re
from datetime import date, datetime

import build_archive_db as old_parser
from conftest import FIX, REC
from rec_identity import release_key
from rec_ledger import Ledger, build_ledger
from rec_render import TZ, _heading, assemble_day, render_markdown, sidecar, write_outputs

NOW = datetime(2026, 12, 4, 10, 0, tzinfo=TZ)
OLD_1204 = REC / "2026" / "12" / "2026-12-04.md"
STAN_GETZ = "The Sound in San Francisco: Live at Keystone Korner"
ACL_LINE = ("**出处**: [ACL 2026 ~ The Happiest Music of the Year]"
            "(https://acloserlisten.com/2026/12/04/acl-2026-the-happiest-music-of-the-year/)（乐评合集）")
TIERS = ("🌟 杰出 (9-10)", "⭐ 优秀 (7-8)", "👍 不错 (5-6)", "🔹 一般 (3-4)")


def render(proc, ledger=None):
    day = assemble_day(proc, ledger)
    return day, render_markdown(day, now=NOW)


def sections(md: str) -> dict[str, str]:
    parts = re.split(r"^## (.+)$", md, flags=re.M)
    return {parts[i]: parts[i + 1] for i in range(1, len(parts) - 1, 2)}


def heads(text: str) -> list[str]:
    return re.findall(r"^### (.+)$", text, re.M)


def stan_getz_article(score: int) -> dict:
    """按 aaj_stan_getz 这条真实抓取条目造一篇"另一个站点又评了这张碟"的 v2 文章记录。
    字符串都是真的（旧日报 12-02 / 12-04 里的专辑名、来源），只有分数按测试需要给。"""
    url = "https://www.allaboutjazz.com/another-review-of-the-same-album"
    return {"url": url, "site_id": "all_about_jazz", "source": "All About Jazz", "pub_date": "2026-12-04",
            "title": "Stan Getz: The Sound in San Francisco", "archive_pick": False, "tags": "jazz",
            "kind": "album_review", "article_summary": "", "dropped": [], "errors": [], "calls": 1,
            "provider": "replay", "partial": False, "error": None, "mentions": [],
            "releases": [{"key": release_key("Stan Getz", STAN_GETZ), "artist": "Stan Getz", "album": STAN_GETZ,
                          "performers": None, "label": "Resonance Records", "format": "album", "role": "primary",
                          "evidence": "x" * 40, "genre": "jazz", "score": score, "cn_summary": "评" * 200,
                          "verified": "evidence", "source": "All About Jazz", "url": url, "site_id": "all_about_jazz",
                          "pub_date": "2026-12-04", "from_kind": "album_review", "from_title": "Stan Getz: The Sound in San Francisco",
                          "archive_pick": False, "tags": "jazz"}]}


# ── 标题与结构 ─────────────────────────────────────────────


def test_headings_are_album_dash_artist_and_the_roundup_is_split(processed_v2):
    day, md = render(processed_v2)
    s = day["stats"]
    assert (s["articles"], s["releases"], s["recommended"], s["repeats"], s["low"]) == (7, 14, 14, 0, 0)
    assert s["merged"] == 0
    hs = heads(md)
    assert len(hs) == 14 and all(" — " in h for h in hs)
    # 旧日报：合集当一张专辑。新报告：合集里的 10 张各自成条
    assert "ACL 2026 ~ The Happiest Music of the Year" in heads(OLD_1204.read_text(encoding="utf-8"))
    assert "ACL 2026 ~ The Happiest Music of the Year" not in hs
    for h in ("Seasons — Ai Yamamoto", "Megaptera — Rone", "Season V — The Vegetable Orchestra",
              "Answers — Bibio & Dorian Concept", "The Endless Dance — Hannah Peel & Beibei Wang"):
        assert h in hs, h
    assert "Daphnis et Chloé / Le sacre du printemps — Ravel, Stravinsky" in hs
    assert "FOLLOW THE WHITE RABBIT — ゴーストキッド（GHØSTKID）" in hs
    assert "La Bella Vista — Harold Budd" in hs and "o\\i — PETER GABRIEL" in hs
    # 旧日报里那些坏标题（"艺人 :: 专辑" 没拆、"By " 混进艺人名、合集 / 访谈标题当专辑）不再出现
    assert not any(h.startswith(("By ", "Review", "Album Review")) or " — By " in h or "::" in h for h in hs)
    assert "未知专辑" not in md and "未知来源" not in md and "（评分失败）" not in md
    assert md.count(ACL_LINE) == 10 and "**出处**" not in md.replace(ACL_LINE, "")   # 专辑乐评不带出处行


def test_tiers_match_the_scores_and_order(processed_v2):
    day, md = render(processed_v2)
    sec = sections(md)
    where = {h: name for name, body in sec.items() for h in heads(body)}
    assert len(where) == 14
    tier_of = {9: "🌟 杰出 (9-10)", 8: "⭐ 优秀 (7-8)", 7: "⭐ 优秀 (7-8)", 6: "👍 不错 (5-6)"}
    for r in day["releases"]:
        assert where[_heading(r)[4:]] == tier_of[r["score"]]
    assert [n for n in sec if n in TIERS] == ["🌟 杰出 (9-10)", "⭐ 优秀 (7-8)", "👍 不错 (5-6)"]   # 没有条目的档不出
    scores = [r["score"] for r in day["releases"]]
    assert scores == sorted(scores, reverse=True) and (min(scores), max(scores)) == (6, 9)


def test_every_release_block_keeps_the_line_format_old_tools_parse(processed_v2):
    day, md = render(processed_v2)
    blocks = re.split(r"^### ", md, flags=re.M)[1:]
    assert len(blocks) == 14
    for b, r in zip(blocks, day["releases"]):
        title, body = b.split("\n", 1)
        assert old_parser.split_title_artist(title) == (r["album"], r["artist"])
        body = body.split("\n---")[0]
        assert old_parser.RE_STYLE.search(body) and old_parser.RE_SCORE.search(body) and old_parser.RE_SOURCE.search(body)
        score = old_parser.RE_SCORE.search(body)
        assert score.group(1) == str(r["score"]) and f"**评分**: {r['score']}/10" in body
        src = old_parser.RE_SOURCE.search(body)
        assert (src.group(1), src.group(2)) == (r["source"], r["url"])
        assert body.rstrip().endswith("*") or body.rstrip().endswith(r["cn_summary"][-10:])


def test_classical_block_shows_performers_label_and_the_verbatim_quote(processed_v2):
    _, md = render(processed_v2)
    i = md.index("### Daphnis et Chloé / Le sacre du printemps — Ravel, Stravinsky")
    block = md[i:].split("\n---")[0]
    assert "**演奏**: Rafael Payare, Orchestre symphonique de Montréal" in block
    assert "**厂牌**: Pentatone" in block
    assert "**评分**: 6/10  ⭐⭐⭐" in block
    assert re.search(r"^> 原文：\*.+\*$", block, re.M)
    assert "Review:" not in block


def test_articles_without_releases_are_listed_as_news(processed_v2):
    day, md = render(processed_v2)
    sec = sections(md)
    s = day["stats"]
    assert s["kinds"] == {"album_review": 4, "multi_review": 1, "news": 1, "non_music": 1}
    assert s["news"] == 1
    news = sec["📰 资讯与专题"]
    assert ("[New and Forthcoming Releases from Intakt Records]"
            "(https://avantmusicnews.com/2026/12/03/new-and-forthcoming-releases-from-intakt-records/)") in news
    assert day["articles"][0]["summary"][:40] in news and "Avant Music News · 新闻" in news
    # 影视产业新闻（non_music）不是音乐资讯；只有标题的条目没有内容可列
    assert "IMDA" not in md and "Lustmord" not in md
    assert "🗒 合集提及" not in sec and "🔁 此前已推荐过" not in sec       # 没有内容的栏目不出空壳


# ── 头尾与降级说明 ─────────────────────────────────────────


def test_header_and_footer_state_the_numbers_and_llm_usage(processed_v2):
    day, md = render(processed_v2)
    s = day["stats"]
    assert md.startswith("# 🎵 每日音乐推荐 — 2026-12-04\n")
    assert (f"共整理 7 篇文章（乐评 5 篇，另有新闻 / 访谈 / 专题 1 篇），从中提取出 14 张被实际评述的发行，"
            f"筛选 14 条推荐。") in md
    assert "评分范围 3-10 分。" in md
    assert "*生成时间：2026-12-04 10:00（北京时间）*" in md
    assert "*数据来源：7 篇文章 → 14 张发行 → 推荐 14 条*" in md
    assert ("*LLM：replay，9 次调用，输入 20000 / 输出 60000 token（其中思考 45000），用时 10 分*") in md
    assert "⚠" not in md and s["failed"] == 0
    assert md.endswith("\n")


def test_failed_and_truncated_articles_are_called_out(processed_v2):
    proc = copy.deepcopy(processed_v2)
    recs = list(proc["articles"].values())
    recs[0].update(error="all-failed", kind="", releases=[], mentions=[],
                   errors=["第1段 all-failed: Error code: 429 - 已达到 Token Plan 用量上限 (2056)"])
    recs[1]["partial"] = True
    recs[1]["errors"] = ["第2段输出到预算上限仍被截断，只取回已完整的部分"]
    day, md = render(proc)
    assert (day["stats"]["failed"], day["stats"]["partial"]) == (1, 1)
    assert ("*⚠ 未完成：1 篇抽取失败，下次运行自动重试；"
            "1 篇结果不完整（长文部分段落失败或输出被截断）。当天的推荐可能偏少。*") in md


def test_low_scores_are_not_shown_but_stay_in_the_structured_output(processed_v2):
    proc = copy.deepcopy(processed_v2)
    budd = next(r for rec in proc["articles"].values() for r in rec["releases"] if r["artist"] == "Harold Budd")
    budd["score"] = 2                                  # 低于 3 分：用户要求不展示
    day, md = render(proc)
    assert "La Bella Vista — Harold Budd" not in heads(md) and "La Bella Vista" not in md
    assert day["stats"]["low"] == 1 and day["stats"]["recommended"] == 13
    assert any(r["score"] == 2 and r["artist"] == "Harold Budd" for r in sidecar(day)["releases"])


def test_empty_day_keeps_the_old_wording():
    day = assemble_day({"meta": {"schema": 2, "date": "2026-12-04"}, "articles": {}})
    md = render_markdown(day, now=NOW)
    assert "# 🎵 每日音乐推荐 — 2026-12-04\n\n共整理 0 篇文章，筛选 0 条推荐。\n" in md
    assert heads(md) == [] and "**来源**" not in md
    assert sidecar(day)["releases"] == []


# ── 同日合并与跨日抑制 ─────────────────────────────────────


def test_same_album_from_two_sites_is_one_entry_with_a_cross_reference(processed_v2):
    proc = copy.deepcopy(processed_v2)
    first = next(rec for rec in proc["articles"].values() if rec["releases"] and rec["releases"][0]["artist"] == "Harold Budd")
    other = copy.deepcopy(first["releases"][0])
    other.update(source="The Quietus", url="https://thequietus.com/quietus-reviews/etc/harold-budd-la-bella-vista-review/",
                 score=8, cn_summary="另一个站点的两句话。", role="secondary")
    proc["articles"]["qui-1"] = {**stan_getz_article(7), "url": other["url"], "source": "The Quietus",
                                 "site_id": "the_quietus", "releases": [other]}
    day, md = render(proc)
    budd = next(r for r in day["releases"] if r["artist"] == "Harold Budd")
    assert day["stats"]["merged"] == 1 and len(heads(md)) == 14
    assert budd["role"] == "primary" and budd["cn_summary"] != "另一个站点的两句话。"       # 整篇乐评优先
    assert budd["also_sources"] == [{"source": "The Quietus", "url": other["url"], "score": 8}]
    assert ("**另评**: [The Quietus](https://thequietus.com/quietus-reviews/etc/harold-budd-la-bella-vista-review/)（8/10）") in md


def test_album_recommended_two_days_ago_is_not_repeated(processed_v2):
    """真实场景：Harold Budd 的 La Bella Vista 在 12-02 的日报里推过
    （'### Harold Budd :: La Bella Vista'，7/10），12-04 的抓取里 Aquarium Drunkard 这篇又出现了。"""
    ledger = build_ledger(FIX, date(2026, 12, 4))
    day, md = render(processed_v2, ledger)
    s = day["stats"]
    assert (s["releases"], s["recommended"], s["repeats"]) == (14, 13, 1)
    assert "La Bella Vista — Harold Budd" not in heads(md)
    rep = day["repeats"][0]
    assert rep["prior"] == {"first_date": "2026-12-02", "date": "2026-12-02", "score": 7, "role": "primary",
                            "source": "Aquarium Drunkard", "legacy": True,
                            "url": "https://aquariumdrunkard.com/2026/12/02/harold-budd-la-bella-vista/"}
    sec = sections(md)["🔁 此前已推荐过"]
    assert "La Bella Vista — Harold Budd" in sec and "首次推荐 2026-12-02" in sec and "（7/10）" in sec
    assert (f"[Aquarium Drunkard](https://aquariumdrunkard.com/2026/12/02/harold-budd-la-bella-vista/)评 6/10") in sec
    # 重复的只列一笔，不占 ### 标题：按 ### 计数的旧工具不会把它算成新推荐
    assert len(heads(md)) == 13 and s["releases"] == 14
    side = sidecar(day)
    assert sum(1 for r in side["releases"] if r["artist"] == "Harold Budd") == 1     # 明天的台账仍然知道它


def test_repeat_rules_score_jump_and_mention_upgrade(processed_v2):
    ledger = build_ledger(FIX, date(2026, 12, 4))
    album = "The Sound in San Francisco: Live at Keystone Korner"
    assert ledger.prior("Stan Getz", album).last_score == 7          # 12-02 推过，7/10
    # 同一个水平再来一次 → 压掉
    proc = copy.deepcopy(processed_v2)
    proc["articles"]["aaj-again"] = stan_getz_article(6)
    day, md = render(proc, ledger)
    again = next(r for r in day["repeats"] if r["album"] == album)       # Harold Budd 那张同样是重复
    assert again["prior"]["date"] == "2026-12-02" and again["prior"]["score"] == 7
    assert album not in "".join(heads(md)) and len(heads(md)) == 13
    assert "The Sound in San Francisco: Live at Keystone Korner — Stan Getz" not in heads(md)
    # 当时分数不高（≤4）、这次评价明显不同（≥8）→ 允许再进主列表，并注明
    low = Ledger()
    low.add("2026-12-02", "Stan Getz", album, score=4, role="primary", source="All About Jazz", url="https://a/1", legacy=True)
    proc = copy.deepcopy(processed_v2)
    proc["articles"]["aaj-again"] = stan_getz_article(9)
    day, md = render(proc, low)
    assert "The Sound in San Francisco: Live at Keystone Korner — Stan Getz" in heads(md)
    upgraded = next(r for r in day["releases"] if r["album"] == album)
    assert upgraded["again"] == "score" and "**再评**: 此前评分不高，这次评价明显不同" in md
    # 上次只是在合集里被列名，这次有了实质评述 → 也允许
    mention = Ledger()
    mention.add("2026-11-20", "Stan Getz", album, score=None, role="mention", source="A Closer Listen", url="https://b/1")
    day, md = render(proc, mention)
    assert "The Sound in San Francisco: Live at Keystone Korner — Stan Getz" in heads(md)
    upgraded = next(r for r in day["releases"] if r["album"] == album)
    assert upgraded["again"] == "mention" and "**再评**: 此前只在合集里被列名，这次有了实质评述" in md
    assert day["repeats"] == []                                        # 上次只是提及：不算重复


def test_mentions_are_grouped_under_their_roundup(processed_v2):
    """合集里只是被列名的发行：不评分、不进主列表，按来源文章归到"合集提及"。
    这里用真实的合集文章 + 它真实评述过的一张的名字，造出 role=mention 的条目。"""
    proc = copy.deepcopy(processed_v2)
    acl = next(rec for rec in proc["articles"].values() if rec["kind"] == "multi_review")
    rone = next(r for r in acl["releases"] if r["artist"] == "Rone")
    acl["releases"] = [r for r in acl["releases"] if r is not rone]
    rone.update(role="mention", score=None, cn_summary="", evidence=None)
    acl["mentions"] = [rone]
    day, md = render(proc)
    sec = sections(md)
    assert "Megaptera — Rone" not in heads(md) and day["stats"]["mentions"] == 1
    line = (f"- [ACL 2026 ~ The Happiest Music of the Year]"
            f"(https://acloserlisten.com/2026/12/04/acl-2026-the-happiest-music-of-the-year/)：Rone — Megaptera")
    assert line in sec["🗒 合集提及"]
    assert sidecar(day)["mentions"] == [{"key": rone["key"], "artist": "Rone", "album": "Megaptera",
                                         "source": "A Closer Listen", "url": acl["url"]}]


def test_write_outputs_produces_report_and_sidecar(tmp_path, processed_v2):
    day = assemble_day(processed_v2, build_ledger(FIX, date(2026, 12, 4)))
    out = tmp_path / "recommend" / "2026" / "12"
    write_outputs(day, out / "2026-12-04.md", out / "2026-12-04.json")
    doc = json.loads((out / "2026-12-04.json").read_text(encoding="utf-8"))
    assert doc["schema"] == 2 and doc["date"] == "2026-12-04"
    assert len(doc["releases"]) == 14 and len(doc["articles"]) == 1 and doc["mentions"] == []
    r = next(x for x in doc["releases"] if x["artist"] == "Ai Yamamoto")
    assert r == {"key": release_key("Ai Yamamoto", "Seasons"), "artist": "Ai Yamamoto", "album": "Seasons", "score": 8,
                 "role": "primary", "source": "A Closer Listen", "url": r["url"], "from_kind": "multi_review",
                 "verified": "evidence", "tags": "experimental ambient drone field recording"}
    assert "archive_pick" not in r                                   # False / 空值不写进旁车
    assert "evidence" not in r and "cn_summary" not in r              # 正文已在 markdown 里，旁车只留身份与结构
    assert "此前已推荐过" in (out / "2026-12-04.md").read_text(encoding="utf-8")
