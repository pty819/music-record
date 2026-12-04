"""rec_text 的测试。输入全部是真实抓到的正文 / 标题。"""
from conftest import FIX, load_jsonl

from rec_text import (
    chunk_text,
    html_to_text,
    norm_match,
    paragraphs,
    strip_feed_boilerplate,
    title_from_feed_footer,
)


def test_html_keeps_paragraph_boundaries(raw_rss):
    """真实 RSS 原文：<p> 之间必须断段，旧管线会把它们粘成一个词。"""
    ad = next(x for x in raw_rss if x["site_id"] == "aquarium_drunkard")
    text = html_to_text(ad["raw_html"])
    paras = paragraphs(text)
    assert len(paras) == 3, paras
    assert paras[0].startswith("In 2003, music producer Daniel Lanois")
    assert paras[1].startswith("As the story goes, Budd began improvising")
    # 行内标签去掉后前后词不能粘连
    assert "become La Bella Vista (2003), an ephemeral" in paras[1]
    assert "<" not in text and "<a href" not in text


def test_html_unescapes_entities_that_legacy_left(raw_rss):
    """旧 get_body 只手工替换 6 个实体；数值实体、&nbsp;、\\xa0 会原样进 prompt。"""
    igloo = next(x for x in raw_rss if x["site_id"] == "igloo_magazine")
    text = html_to_text(igloo["raw_html"])
    for leftover in ("&#8217;", "&#8220;", "&nbsp;", "&amp;", "\xa0"):
        assert leftover not in text, leftover
    assert "Berlin’s Clima returns to appendix.files" in text          # &#8217; → ’
    # 标题 / 图片标签的属性不该漏进正文
    assert "wp-image-190290" not in text and "style=" not in text
    assert "Music to inhabit rather than simply hear" in text           # <h3><strong> 保留文字
    acl = next(x for x in raw_rss if x["site_id"] == "a_closer_listen")
    t2 = html_to_text(acl["raw_html"])
    assert "we don’t know we need happy music until we need happy music" in t2   # &#8217; 与 \xa0
    assert "resize=300%2C300" not in t2                                  # <img> 属性不进正文


def test_br_separates_roundup_heading_from_its_description(raw_rss):
    """真实合集结构：<strong>艺人 ~ <em>专辑</em></strong>(厂牌)<br>评述 —— <br> 必须断行。"""
    acl = next(x for x in raw_rss if x["site_id"] == "a_closer_listen")
    paras = paragraphs(html_to_text(acl["raw_html"]))
    heads = [p for p in paras if " ~ " in p and len(p) < 120]
    assert "Ai Yamamoto ~ Seasons (Someone Good)" in heads
    assert any(p.startswith("From spring storms to lawnmowers") for p in paras)


def test_real_archive_title_with_nbsp_is_cleaned():
    """归档库里真实出现过的标题（music_archive.db）：实体未解码 + 元数据粘进了标题。"""
    real = "No Title - No ProblemsCassette, Compilation,&nbsp;C60ZNS Tapes&nbsp;– noneGerman"
    assert html_to_text(real) == "No Title - No ProblemsCassette, Compilation, C60ZNS Tapes – noneGerman"


def test_plain_text_without_tags_is_only_normalized():
    """已经是纯文本的旧正文（标签早被剥掉）不该被二次破坏。"""
    a = next(x for x in load_jsonl("articles.jsonl") if x["_fixture_id"] == "ad_harold_budd")
    out = html_to_text(a["body"])
    assert out.startswith(a["body"].strip()[:120].strip())
    assert "  " not in out


def test_wordpress_feed_footer_is_stripped_and_title_recovered(raw_rss):
    """真实 WordPress feed 页脚："The post X first appeared on Y." 要剥掉，且能从中找回标题。"""
    ad = next(x for x in raw_rss if x["site_id"] == "aquarium_drunkard")
    text = html_to_text(ad["raw_html"])
    assert title_from_feed_footer(text) == "Harold Budd :: La Bella Vista"
    cleaned, removed = strip_feed_boilerplate(text)
    assert removed == 1
    assert "first appeared on" not in cleaned
    assert len(paragraphs(cleaned)) == 2
    # 没有页脚的正文不被误伤
    igloo = next(x for x in raw_rss if x["site_id"] == "igloo_magazine")
    t2 = html_to_text(igloo["raw_html"])
    c2, r2 = strip_feed_boilerplate(t2)
    assert r2 == 0 and c2 == t2


def test_wordpress_feed_footer_glued_onto_a_flattened_body():
    """旧抓取器把整篇压成一行，页脚粘在最后一句后面（真实条目 ad_harold_budd 的正文尾部）。"""
    flattened = ("In 2003, music producer Daniel Lanois hosted a party. "
                 "Budd’s impromptu performance would become La Bella Vista. "
                 "The post Harold Budd :: La Bella Vista first appeared on Aquarium Drunkard.")
    cleaned, removed = strip_feed_boilerplate(flattened)
    assert removed == 1
    assert cleaned == flattened[: -len(" The post Harold Budd :: La Bella Vista first appeared on Aquarium Drunkard.")]
    assert title_from_feed_footer(cleaned) == ""            # 剥掉之后就找不到了
    # 只在文末生效：同形状的句子出现在正文中间、后面还有段落时不动
    mid = ("Intro paragraph.\n\n"
           "The post about her first appeared on her blog.\n\n"
           "Closing paragraph that still belongs to the article.")
    assert strip_feed_boilerplate(mid) == (mid, 0)


def test_flattened_teaser_ending_in_an_appeared_first_footer():
    """Jazz Journal 真实正文（旧抓取器压成一行）：结尾是 "The post X appeared first on Y."。
    曾经因为段落级页脚规则写得太宽，整段被当成页脚清空。"""
    real = ("Kurt Elling and the WDR Big Band: In The Brass Palace Kurt Elling found his route into jazz "
            "despite an upbringing and education that gave an indication that his future lay in matters of "
            "the church, his father being a Lutheran minister. Consequently, the loss to things spiritual "
            "became a huge gain for the art […] The post Reviewed: Kurt Elling and the WDR Big Band | "
            "Asaf Yuria | Eric Dolphy appeared first on Jazz Journal.")
    cleaned, removed = strip_feed_boilerplate(real)
    assert removed == 1
    assert cleaned.startswith("Kurt Elling and the WDR Big Band: In The Brass Palace")
    assert cleaned.endswith("became a huge gain for the art […]")
    assert title_from_feed_footer(real) == (
        "Reviewed: Kurt Elling and the WDR Big Band | Asaf Yuria | Eric Dolphy")


def test_chunking_is_paragraph_aligned_on_real_html(raw_rss):
    """真实合集 HTML（多段落）：每块都由完整段落组成，顺序不变、不丢不重。"""
    acl = html_to_text(next(x for x in raw_rss if x["site_id"] == "a_closer_listen")["raw_html"])
    paras = paragraphs(acl)
    assert len(paras) >= 15
    chunks = chunk_text(acl, 1500)
    assert len(chunks) >= 3 and all(len(c) <= 1500 for c in chunks)
    assert [p for c in chunks for p in paragraphs(c)] == paras


def test_chunking_hard_splits_a_flattened_long_body_at_sentences():
    """真实最长文（bandwagon 18,552 字符，旧抓取器已压成单段）：不超上限、不丢字、切点在句末。"""
    a = next(x for x in load_jsonl("articles.jsonl") if x["_fixture_id"] == "bw_seven_artists_long")
    chunks = chunk_text(a["body"], 3500)
    assert len(chunks) >= 5
    assert all(len(c) <= 3500 for c in chunks)
    assert "".join("".join(chunks).split()) == "".join(a["body"].split())
    for c in chunks[:-1]:
        assert c[-1] in ".!?\"”’)", repr(c[-40:])
    # 短文只有一块
    b = next(x for x in load_jsonl("articles.jsonl") if x["_fixture_id"] == "faf_green_ray")
    assert len(chunk_text(b["body"], 3500)) == 1


def test_norm_match_ignores_punctuation_quotes_and_width():
    """证据校验用的归一化：真实标题里的弯引号 / 全角字符不应影响匹配。"""
    assert norm_match("Harold Budd :: La Bella Vista") == "haroldbuddlabellavista"
    assert norm_match("“Shy Occult / Laters”") == norm_match("Shy Occult Laters")
    assert norm_match("ＭＡＸ Ｃｏｏｐｅｒ") == norm_match("Max Cooper")
    assert norm_match("Bibio & Dorian Concept") == "bibiodorianconcept"
