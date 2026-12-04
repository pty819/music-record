"""rec_ingest 的测试：抓取产物 → Article。输入是真实抓取条目。"""
import json
import shutil

from conftest import FIX

from rec_ingest import build_articles, is_spam, load_sources, merge_same_url, to_article
from rec_text import html_to_text
from rec_identity import release_key  # noqa: F401  (确保包可导入)
from url_norm import item_key, normalize_url

DAY = FIX / "day_2026-12-04"


def test_unsplit_title_comes_from_legacy_album_field(art):
    """aquarium_drunkard 真实条目：抓取器拆不出 'Harold Budd :: La Bella Vista'，整条标题落在 album。"""
    a = to_article(art("ad_harold_budd"))
    assert a["title"] == "Harold Budd :: La Bella Vista"
    assert a["title_source"] == "album"
    # 抓取器没拆出来，就不该给 LLM 任何"线索"
    assert a["hint_artist"] == "" and a["hint_album"] == ""
    assert a["key"] == item_key(art("ad_harold_budd"))
    assert a["site_id"] == "aquarium_drunkard" and a["source"]


def test_feed_footer_is_stripped_from_legacy_body(art):
    """旧 get_body 把 WordPress 页脚留在了正文里；页脚重复了标题里的名字，会污染证据校验。"""
    a = to_article(art("ad_harold_budd"))
    assert "first appeared on" not in a["text"]
    assert a["text"].startswith("In 2003, music producer Daniel Lanois")


def test_split_that_lost_the_title_is_recovered_from_the_footer(art):
    """the_classic_review 真实的对调拆分：'Review: Ravel' 进了 artist，原始标题被拆丢。
    feed 页脚里有原始标题 → 找回来；抓取器的拆分只留作线索。"""
    a = to_article(art("tc_ravel_swapped"))
    assert a["title_source"] == "footer"
    assert a["title"] == ("Review: Ravel – Daphnis et Chloé, Stravinsky – Le sacre du printemps – "
                          "Orchestre Symphonique de Montréal, Rafael Payare")
    assert a["hint_artist"] == "Review: Ravel"            # 原样保留，但只是线索不是结论
    assert a["hint_album"].startswith("Daphnis et Chloé")
    assert "first appeared on" not in a["text"]


def test_all_about_jazz_by_prefix_is_cleaned_from_hint(art):
    a = to_article(art("aaj_stan_getz"))
    assert a["hint_artist"] == "Stan Getz"            # 抓取器给的是 "By Stan Getz"
    assert a["hint_album"] == "The Sound in San Francisco: Live at Keystone Korner"
    assert a["title"] == "Stan Getz — The Sound in San Francisco: Live at Keystone Korner"   # 没留原始标题，按两个字段拼


def test_unknown_placeholder_album_is_not_a_hint(art):
    """真实占位符：downbeat 抓不到专辑名时写 '[Unknown]'。"""
    item = {"album": "[Unknown]", "artist": "Someone", "url": "https://x/1", "site_id": "downbeat"}
    assert to_article(item)["hint_album"] == ""


def test_title_only_article_has_no_text(art):
    a = to_article(art("amn_lustmord_empty"))
    assert a["title"] == "Lustmord Interview" and a["text_chars"] == 0


def test_jazz_journal_teaser_keeps_its_text_and_recovers_title(art):
    """真实条目：压扁的一行 + "The post … appeared first on Jazz Journal." 页脚。
    曾经整段被清空，文章被当成"只有标题"。"""
    a = to_article(art("jj_kurt_elling"))
    assert a["text_chars"] > 300
    assert a["text"].startswith("Kurt Elling and the WDR Big Band: In The Brass Palace")
    assert a["title"] == "Reviewed: Kurt Elling and the WDR Big Band | Asaf Yuria | Eric Dolphy"


def test_wordpress_footer_recovers_a_lost_title(raw_rss):
    """标题被旧抓取器拆丢时，feed 页脚里的原始标题可以找回来。"""
    ad = next(x for x in raw_rss if x["site_id"] == "aquarium_drunkard")
    legacy_body = html_to_text(ad["raw_html"])          # 含 "The post X first appeared on Y."
    assert "first appeared on" in legacy_body
    item = {"album": "La Bella Vista", "artist": "Harold Budd", "url": "https://aquariumdrunkard.com/x/",
            "site_id": "aquarium_drunkard", "body": legacy_body}
    a = to_article(item)
    assert (a["title"], a["title_source"]) == ("Harold Budd :: La Bella Vista", "footer")
    assert "first appeared on" not in a["text"]


def test_explicit_title_field_is_kept_verbatim():
    """roots_world 抓取器已经输出 title 字段（真实行为）：有它就以它为准。"""
    item = {"title": "Ana Lua Caiano ~ Devagar Que A Vida é Curta", "album": "Devagar Que A Vida é Curta",
            "artist": "Ana Lua Caiano", "url": "https://rootsworld.com/rw/review/x", "site_id": "roots_world"}
    a = to_article(item)
    assert a["title"] == "Ana Lua Caiano ~ Devagar Que A Vida é Curta" and a["title_source"] == "title"
    assert (a["hint_artist"], a["hint_album"]) == ("Ana Lua Caiano", "Devagar Que A Vida é Curta")


def test_archive_pick_is_flagged(art):
    """fluid_radio 走存档抽取（sites.json 的 archive_source），报告里要标明不是 36 小时内的新片。"""
    assert to_article(art("fr_species"))["archive_pick"] is True
    assert to_article(art("ad_harold_budd"))["archive_pick"] is False


def test_spam_rules_keep_the_real_signatures():
    """规则原样搬自旧 is_non_review_content：boomkat 商品页三元组、fluid_radio 博彩污染。"""
    product = {"site_id": "boomkat", "body": "MP3 Release £8.99 — Add to crate", "url": "https://b/1"}
    assert is_spam(product) == "product_page"
    casino = {"site_id": "fluid_radio", "body": "Best Non GamStop Casino Offers for UK Players", "url": "https://f/1"}
    assert is_spam(casino) == "spam_fluid_radio"                 # 站点特化规则先于通用规则
    generic = {"site_id": "any_site", "body": "the best online gambling platform this year", "url": "https://g/1"}
    assert is_spam(generic) == "spam_generic"
    real_review = {"site_id": "fluid_radio", "body": "Bing & Ruth Species review text", "url": "https://f/2"}
    assert is_spam(real_review) is None


def test_ingest_on_a_real_day_matches_the_old_merge(tmp_path):
    """2026-12-04 真实的一天：RSS + HTML + Camofox 晚到文件。URL 集合要覆盖旧 merge_scraped 的产出，
    且每条都有 site_id 和身份键。"""
    day = tmp_path / "2026-12-04"
    shutil.copytree(DAY, day)
    (day / "scraped_raw.json").unlink()                 # 旧管线的输出不参与新接入
    items, sources = load_sources(day)
    doc = build_articles(day)
    arts = doc["articles"]
    # 独立口径：源文件里所有 URL 规范化去重后的数量（无 URL 的条目各算一条）
    urls = []
    for name in list(sources):
        raw = json.loads((day / name).read_text(encoding="utf-8"))
        urls += [i.get("url") or "" for i in (raw.get("items") or [])]
    assert len(arts) == len({normalize_url(u) for u in urls if u}) + sum(1 for u in urls if not u)
    assert len({a["key"] for a in arts}) == len(arts)
    assert all(a["site_id"] for a in arts)
    # 旧 merge_scraped 当时产出的 96 条必须一条不少
    oracle = json.loads((FIX / "day_2026-12-04" / "scraped_raw.json").read_text(encoding="utf-8"))["items"]
    mine = {a["key"] for a in arts}
    assert {normalize_url(i["url"]) for i in oracle} <= mine
    # 标题来源只有这几种；凡是"整条标题落在 album"的条目，不许再把它当专辑线索
    assert set(a["title_source"] for a in arts) <= {"title", "album", "footer", "fields", ""}
    unsplit = [a for a in arts if a["title_source"] == "album"]
    assert unsplit, "真实数据里一定有拆不开的标题"
    assert all(a["hint_artist"] == "" and a["hint_album"] == "" for a in unsplit)
    # 真实的一天（抓取器适配前）里两种来源并存：整条落在 album 的、拆过丢了标题的。
    # 抓取器适配后新抓的数据才会出现 title 来源，由上面 title_source 的取值集合约束。
    assert {"album", ""} <= set(a["title_source"] for a in arts)


def test_roundup_page_split_by_its_scraper_becomes_one_article_with_every_review(art):
    """真实数据：point_of_departure 的合集页被它自己的抓取器拆成 5 条共用一个 URL 的条目
    （PoD96MoreMoments2.html）。只按 URL 去重会丢掉后 4 段乐评——这正是"总结篇只出一个条目"的老毛病。"""
    items = json.loads((DAY / "point_of_departure_reviews.json").read_text(encoding="utf-8"))["items"]
    url = "https://pointofdeparture.org/PoD96/PoD96MoreMoments2.html"
    group = [i for i in items if i["url"] == url]
    assert len(group) == 5
    a = to_article(merge_same_url(group))
    for artist, album in (("Ran Blake + Dominique Eade", "Roots & Byways"),
                          ("Marion Brown", "Live in Europe, 1968 & 1972"),
                          ("Columbia Icefield", "A Silence Opens"),
                          ("Charles Downs Quartet", "inner")):
        assert f"{artist} — {album}" in a["text"]            # 每段的艺人 / 专辑写回段首
    for body in (group[0]["body"], group[1]["body"], group[2]["body"]):
        assert body.strip()[:200] in a["text"]               # 各段乐评原文都在
    assert (a["hint_artist"], a["hint_album"]) == ("", "")   # 一篇里有好几张，不能拿其中一个当线索
    arts = [x for x in build_articles(DAY)["articles"] if x["url"] == url]
    assert len(arts) == 1 and arts[0]["text"] == a["text"]


def test_same_review_in_two_source_files_keeps_the_longest_body():
    """真实数据：mikiki 每篇在 html_reviews.json 里都出现两次（内容相同）。不能拼成两遍。"""
    items = json.loads((DAY / "html_reviews.json").read_text(encoding="utf-8"))["items"]
    url = "https://mikiki.tokyo.jp/articles/-/46799"
    group = [i for i in items if i["url"] == url]
    assert len(group) == 2
    merged = merge_same_url(group)
    assert merged["body"] == group[0]["body"] and merged["album"] == group[0]["album"]


def test_structured_listing_without_a_title_gets_one_from_its_fields(art):
    """真实条目（all_about_jazz 的旧抓取产物）：没有 title，艺人和专辑是列表页上分开的两个字段，
    艺人还带着 "By"。拼出标题，线索里的 By 去掉。"""
    a = to_article(art("aaj_stan_getz"))
    assert (a["title"], a["title_source"]) == (
        "Stan Getz — The Sound in San Francisco: Live at Keystone Korner", "fields")
    assert (a["hint_artist"], a["hint_album"]) == ("Stan Getz", "The Sound in San Francisco: Live at Keystone Korner")


def test_per_item_site_ids_from_the_old_sea_of_tranquility_scraper_are_normalized(art):
    """真实产物：旧抓取器给每条写了 'sot_review_<id>' 这种 site_id（一个站被拆成几十个"站"）。"""
    item = dict(art("tc_ravel_swapped"), site_id="sot_review_25629", url="https://www.seaoftranquility.org/reviews.php?op=showcontent&id=25629")
    assert to_article(item)["site_id"] == "sea_of_tranquility"
    items = json.loads((DAY / "sea_of_tranquility_reviews.json").read_text(encoding="utf-8"))["items"]
    assert {i["site_id"] for i in items} == {f"sot_review_{i['site_id'].split('_')[-1]}" for i in items}   # 存档里确实如此
    assert {to_article(i)["site_id"] for i in items} == {"sea_of_tranquility"}
