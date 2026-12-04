"""rec_llm 的测试：用录制的真实 LLM 响应（tests/fixtures/llm/）回放，不联网。

录制来自 2026-12-04 对 tests/fixtures/articles.jsonl 的真实调用：
    python3 bin/rec_llm.py --fixtures --ids a,b,c --record tests/fixtures/llm
"""
import json
import re

import pytest

from conftest import FIX, llm_path
from rec_identity import norm_artist, norm_name
from rec_ingest import to_article
from rec_llm import (
    build_prompt,
    evidence_found,
    extract_article,
    merge_parts,
    parse_response,
    validate_release,
)
from rec_text import chunk_text, html_to_text, norm_match, paragraphs


def article(art, fid):
    return to_article(art(fid))


def replay(fid: str, art):
    """按文章 URL 找到录制，返回逐块回放的 caller。"""
    a = article(art, fid)
    path = llm_path(a["url"])
    assert path.exists(), f"缺少 {fid} 的录制：{path}"
    rec = json.loads(path.read_text(encoding="utf-8"))
    it = iter(c["raw"] for c in rec["chunks"])
    return lambda prompt: (next(it), "replay")


def only(result):
    assert result["error"] is None, result
    return result["releases"]


def test_real_album_review_is_extracted_with_verbatim_evidence(art):
    r = extract_article(article(art, "ad_harold_budd"), replay("ad_harold_budd", art))
    rels = only(r)
    assert r["kind"] == "album_review" and len(rels) == 1
    x = rels[0]
    assert (x["artist"], x["album"], x["format"], x["role"]) == ("Harold Budd", "La Bella Vista", "album", "primary")
    assert x["verified"] == "evidence"                    # 引用逐字来自正文
    assert isinstance(x["score"], int) and 1 <= x["score"] <= 10
    assert x["genre"].count(" / ") >= 1 and len(x["cn_summary"]) >= 100
    assert r["dropped"] == [] and r["mentions"] == []


def test_review_for_which_the_model_gives_no_release_is_not_silently_lost():
    """2026-12-04 的真实运行（GLM-5.3-Flash）：boomkat 的单曲评述 'serpentwithfeet — sentinel' 被判成
    album_review，却没有给出任何发行——不进推荐、不进资讯、dropped 也是空的，一声不响地没了。
    模型输出自相矛盾时要留痕：改成 feature（概要进"资讯与专题"），dropped 记 no_release。
    文章和概要都是那次运行里的真实数据。"""
    from rec_ingest import build_articles

    day = FIX / "day_2026-12-04"
    a = next(x for x in build_articles(day)["articles"] if x["title"] == "serpentwithfeet — sentinel")
    summary = ("Boomkat乐评评述serpentwithfeet新发行《sentinel》：融合R&B、福音与工业质感的吟唱式作品，"
               "为其即将发行的EP预热。")
    raw = json.dumps({"kind": "album_review", "article_summary": summary, "releases": []}, ensure_ascii=False)
    r = extract_article(a, lambda prompt: (raw, "glm"))
    assert r["error"] is None and r["releases"] == [] and r["mentions"] == []
    assert r["kind"] == "feature" and r["article_summary"] == summary
    assert r["dropped"] == [{"artist": "", "album": "", "reason": "no_release"}]


def test_real_japanese_release_keeps_names_in_original_script(art):
    """mikiki 真实条目：旧管线把整条 '艺人『专辑』简介…' 当专辑名。"""
    r = extract_article(article(art, "mikiki_ghostkid"), replay("mikiki_ghostkid", art))
    x = only(r)[0]
    assert x["artist"] == "ゴーストキッド（GHØSTKID）"
    assert x["album"] == "FOLLOW THE WHITE RABBIT"          # 不带后面的简介
    assert "ゴーストキッド" in x["cn_summary"]               # 简评里专有名词不音译


def test_real_classical_review_splits_composer_works_performers(art):
    """the_classic_review 真实条目（旧拆分把 'Review: Ravel' 当艺人）。长文分两块，两段各写了
    一个略有差异的专辑名、各给了 7 分和 4 分（每段只看到半篇）→ 必须并成一张，分数取平均。"""
    fid = "tc_ravel_swapped"
    r = extract_article(article(art, fid), replay(fid, art))
    rels = only(r)
    assert r["calls"] == 2 and len(rels) == 1 and r["partial"] is False
    x = rels[0]
    assert x["artist"] == "Ravel, Stravinsky"
    assert x["album"] == "Daphnis et Chloé / Le sacre du printemps"          # 取信息多的那段
    assert x["aka"] == ["Ravel: Daphnis et Chloé – Stravinsky: Le sacre du printemps"]
    assert x["score"] == 6                                                  # round((7 + 4) / 2)
    assert x["label"] == "Pentatone"                                        # 后段才出现的信息不丢
    assert x["performers"] and "Orchestre symphonique de Montréal" in x["performers"]
    assert x["verified"] == "evidence" and len(x["cn_summary"]) > 150
    assert "Review:" not in x["artist"] + x["album"]
    assert r["kind"] == "album_review"


def test_real_roundup_is_split_into_every_entry(art, raw_rss):
    """a_closer_listen 年度榜单：原文正好 10 个条目，旧管线把整篇当成一张专辑。
    模型的 10 条输出要与原文的标题行逐条对上（艺人 / 专辑 / 厂牌）。"""
    fid = "acl_happiest"
    r = extract_article(article(art, fid), replay(fid, art))
    rels = only(r)
    assert r["kind"] == "multi_review" and len(rels) == 10
    raw = next(x for x in raw_rss if x["site_id"] == "a_closer_listen")
    heads = [p for p in paragraphs(html_to_text(raw["raw_html"])) if " ~ " in p and len(p) < 120]
    assert len(heads) == 10
    want = set()
    for h in heads:
        name, rest = h.split(" ~ ", 1)
        m = re.match(r"(.+?)\s*\(([^()]+)\)$", rest)
        album, label = (m.group(1), m.group(2)) if m else (rest, None)
        want.add((norm_artist(name), norm_name(album), label))
    got = {(norm_artist(x["artist"]), norm_name(x["album"]), x["label"]) for x in rels}
    assert got == want
    assert r["dropped"] == [] and r["mentions"] == []
    assert all(x["role"] == "primary" and x["verified"] == "evidence" for x in rels)
    assert all(x["score"] is not None and len(x["cn_summary"]) >= 100 for x in rels)
    # 报告标题行用得上：每条都有艺人和专辑，格式是已知的几种之一
    assert {x["format"] for x in rels} <= {"album", "ep"}


def test_real_non_music_and_news_listing_yield_no_releases(art):
    """bandwagon 的影视产业新闻 → non_music；avant_music_news 的厂牌新片预告（每张一行）→ news，无发行。"""
    r1 = extract_article(article(art, "bw_imda_news"), replay("bw_imda_news", art))
    assert r1["kind"] == "non_music" and r1["releases"] == [] and r1["calls"] == 2
    assert r1["article_summary"]
    r2 = extract_article(article(art, "amn_intakt"), replay("amn_intakt", art))
    assert r2["kind"] == "news" and r2["releases"] == [] and r2["article_summary"]


def test_fabricated_release_from_another_article_is_dropped(art):
    """把别处真实存在、但这篇文章里没有的专辑塞进模型的输出 → 必须被代码拦下。"""
    fid = "ad_harold_budd"
    rec = json.loads(llm_path(article(art, fid)["url"]).read_text(encoding="utf-8"))
    obj = json.loads(rec["chunks"][0]["raw"])
    obj["releases"].append({                                    # Keith Jarrett 的《Roma》来自另一篇文章
        "artist": "Keith Jarrett", "album": "Roma", "performers": None, "label": "ECM", "format": "album",
        "role": "secondary", "evidence": "Standards Live was recorded at the Keystone Korner in 1981.",
        "genre": "jazz", "score": 8, "cn_summary": "这句话是编的。" * 10})
    caller = lambda prompt: (json.dumps(obj, ensure_ascii=False), "replay")  # noqa: E731
    r = extract_article(article(art, fid), caller)
    assert [x["album"] for x in only(r)] == ["La Bella Vista"]
    assert r["dropped"] == [{"artist": "Keith Jarrett", "album": "Roma", "reason": "unverified"}]


def test_paraphrased_evidence_still_passes_when_names_are_in_the_text(art):
    """引用被改写（找不到原句）但名字真的在正文里 → 保留，标记为 names 级校验。"""
    fid = "ad_harold_budd"
    a = article(art, fid)
    text_norm = norm_match(a["title"] + "\n" + a["text"])
    rel, reason = validate_release(
        {"artist": "Harold Budd", "album": "La Bella Vista", "role": "primary",
         "evidence": "This sentence does not appear anywhere in the article at all.",
         "genre": "ambient", "score": 7, "cn_summary": "摘要" * 80}, text_norm)
    assert reason == "ok" and rel["verified"] == "names"


@pytest.mark.parametrize("fid", ["tc_ravel_swapped", "mikiki_ghostkid"])
def test_evidence_found_on_real_quotes_and_rejected_on_paraphrase(art, fid):
    a = article(art, fid)
    text_norm = norm_match(a["title"] + "\n" + a["text"])
    rec = json.loads(llm_path(a["url"]).read_text(encoding="utf-8"))
    real_quote = json.loads(rec["chunks"][0]["raw"])["releases"][0]["evidence"]
    assert evidence_found(real_quote, text_norm)
    assert not evidence_found("An invented quote that is long enough to be tested properly here.", text_norm)
    assert not evidence_found("too short", text_norm)


def test_truncated_output_is_salvaged(art):
    """max_tokens 用尽把 JSON 截断：已完整的部分要捞回来，而不是整篇作废。"""
    rec = json.loads(llm_path(article(art, "mikiki_ghostkid")["url"]).read_text(encoding="utf-8"))
    raw = rec["chunks"][0]["raw"]
    two = raw.replace('"releases":[', '"releases":[' + json.dumps(
        {"artist": "テスト", "album": "X", "role": "primary", "evidence": "x", "genre": "y", "score": 5,
         "cn_summary": "z"}, ensure_ascii=False) + ",", 1)
    cut = two[: int(len(two) * 0.55)]
    with pytest.raises(json.JSONDecodeError):
        json.loads(cut)
    salvaged = parse_response(cut)
    assert salvaged["kind"] == "album_review"
    assert [r["album"] for r in salvaged["releases"]] == ["X"]     # 第一个完整对象保住，残缺的丢掉


def test_title_only_and_spam_short_circuit_without_llm_calls(art):
    calls = []
    spy = lambda prompt: (calls.append(1) or (None, "spy"))  # noqa: E731
    r1 = extract_article(article(art, "amn_lustmord_empty"), spy)
    assert r1["kind"] == "title_only" and r1["calls"] == 0
    spam = to_article({"site_id": "fluid_radio", "url": "https://f/1", "album": "Non GamStop Casino Offers",
                       "body": "non gamstop casino bonuses " * 5})
    r2 = extract_article(spam, spy)
    assert r2["kind"] == "spam" and r2["calls"] == 0
    assert calls == []


def test_all_failed_is_reported_not_raised(art):
    r = extract_article(article(art, "ad_harold_budd"), lambda prompt: (None, "all-failed"))
    assert r["error"] == "all-failed" and r["calls"] == 1 and r["releases"] == []


def test_failures_carry_a_human_readable_reason(art):
    """真实事故：MiniMax 推理模型把输出预算全部用于思考、正文为空，旧代码静默当成失败，日志里什么都没有。
    现在每条失败 / 截断都要带原因，进 processed.json 和报告脚注。"""
    a = article(art, "ad_harold_budd")
    quota = "Error code: 429 - 已达到 Token Plan 用量上限：请升级 Token Plan 套餐或购买积分补充用量。 (2056)"
    r = extract_article(a, lambda prompt: (None, "all-failed", quota))
    assert r["error"] == "all-failed"
    assert r["errors"] == [f"第1段 all-failed: {quota}"]
    rec = json.loads(llm_path(article(art, "mikiki_ghostkid")["url"]).read_text(encoding="utf-8"))
    cut = rec["chunks"][0]["raw"]
    cut = cut[: int(len(cut) * 0.55)]
    r2 = extract_article(article(art, "mikiki_ghostkid"), lambda prompt: (cut, "minimax", "truncated"))
    assert r2["error"] is None and r2["partial"] is True
    assert any("截断" in e for e in r2["errors"])
    r3 = extract_article(a, lambda prompt: ("这不是 JSON", "minimax", ""))
    assert r3["error"] == "all-failed" and "无法解析" in r3["errors"][0]


def test_long_article_is_chunked_and_every_chunk_is_sent(art):
    """真实最长文（bandwagon 18,552 字符）：不再 body[:3000] 截断，逐块送完。"""
    fid = "bw_seven_artists_long"
    a = article(art, fid)
    chunks = chunk_text(a["text"])
    assert len(chunks) >= 5
    sent = []

    def caller(prompt):
        body = prompt.split("## 正文\n", 1)[1].split("\n\n## 第一步", 1)[0]
        sent.append(body)
        return (json.dumps({"kind": "feature", "article_summary": "测试", "releases": []}), "spy")
    r = extract_article(a, caller)
    assert r["calls"] == len(chunks) and r["error"] is None and not r["partial"]
    assert "".join("".join(sent).split()) == "".join(a["text"].split())      # 不丢字
    assert all(len(c) <= 3500 for c in sent)


def test_prompt_carries_site_grammar_and_marks_scraper_hints_advisory(art):
    p = build_prompt(article(art, "ad_harold_budd"), "正文")
    assert "艺人 :: 专辑" in p and "艺人=「Harold Budd」" in p and "专辑=「La Bella Vista」" in p
    assert "惯例有例外" in p
    # 对调的抓取线索（the_classic_review 的 'Review: Ravel'）必须标成可能有错，且带站点惯例
    p2 = build_prompt(article(art, "tc_ravel_swapped"), "正文")
    assert "可能有错" in p2 and "艺人=「Review: Ravel」" in p2 and "作曲家" in p2
    # 拆不出标题的条目不给线索
    p3 = build_prompt(article(art, "acl_happiest"), "正文")
    assert "线索（来自抓取器" not in p3


def test_merge_parts_kind_and_exact_key_dedupe():
    """一段里评了两张不同的 → 合集；同一段里同一张写了两遍 → 留一条。跨段的写法差异由 group_by_release 处理。"""
    two = [{"artist": "Ai Yamamoto", "album": "Seasons"}, {"artist": "Rone", "album": "Megaptera"}]
    assert merge_parts([{"kind": "album_review", "article_summary": "", "releases": two}])["kind"] == "multi_review"
    dup = {"artist": "Rone", "album": "Megaptera", "cn_summary": "短" * 20}
    fuller = {"artist": "Rone", "album": "“Megaptera”", "cn_summary": "长" * 200}
    m = merge_parts([{"kind": "multi_review", "article_summary": "", "releases": [dup, fuller]}])
    assert m["kind"] == "multi_review" and [r["cn_summary"] for r in m["releases"]] == ["短" * 20]


def test_later_chunks_are_told_the_names_already_extracted(art):
    """同一条碟在长文两段里会被写成两个专辑名 → 后面几段的 prompt 必须带上前面已提取的写法。"""
    a = article(art, "tc_ravel_swapped")
    p2 = build_prompt(a, "正文", 2, 3, ["Ravel, Stravinsky — Daphnis et Chloé / Le sacre du printemps"])
    assert "前面几段已经提取到：Ravel, Stravinsky — Daphnis et Chloé / Le sacre du printemps。" in p2
    assert "必须沿用这里的写法" in p2 and "article_summary 填空字符串" in p2
    p1 = build_prompt(a, "正文", 1, 3)
    assert "前面几段" not in p1 and "article_summary 仍然必填" in p1
    assert "这是长文章的第 1/3 段" in p1
    assert "这是长文章" not in build_prompt(a, "正文")


def test_mention_role_is_only_kept_for_roundups():
    text_norm = norm_match("Text mentioning Artist X and Album Y in a listing.")
    mention = {"artist": "Artist X", "album": "Album Y", "role": "mention", "evidence": None}
    rel, reason = validate_release(mention, text_norm)
    assert rel["role"] == "mention" and rel["score"] is None and rel["cn_summary"] == ""
    # 没有分 / 简评的 primary 降级成提及，而不是丢弃
    thin = {"artist": "Artist X", "album": "Album Y", "role": "primary", "evidence": None}
    rel2, reason2 = validate_release(thin, text_norm)
    assert rel2["role"] == "mention" and reason2 == "degraded:mention"
    assert validate_release({"artist": "", "album": ""}, text_norm) == (None, "no_identity")
    assert FIX.exists()
