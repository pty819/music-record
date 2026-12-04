"""rec_identity 的测试。用例里的名字全部是归档库 / 抓取数据 / 模型真实响应里出现过的写法。"""
from rec_identity import (
    ROLE_RANK,
    group_by_release,
    norm_artist,
    norm_name,
    release_key,
    within_day_merge,
)


def key(artist, album):
    return release_key(artist, album)


def test_same_album_written_differently_gets_one_key():
    """归档库里真实分裂成两行的同一张碟：'Mere Mortals — Floating Points'。"""
    # 标题里的引号、逗号、大小写、破折号差异不影响身份
    assert key("Floating Points", "Mere Mortals") == key("Floating Points", "“Mere Mortals”")
    assert key("Keith Jarrett", "Roma") == key("keith jarrett", "ROMA")
    assert key("The Pineapple Thief", "Far and Wide") == key("Pineapple Thief", "Far and Wide")


def test_edition_and_format_noise_is_ignored():
    """同一张碟的不同版本写法（真实风格：'(Deluxe)'、'(CD, Album)'、'- Remastered'）。"""
    base = key("Credo", "We The Disconnected")
    assert base == key("Credo", "We The Disconnected (Deluxe Edition)")
    assert base == key("Credo", "We The Disconnected (CD, Album, 2026)")
    assert base == key("Credo", "We The Disconnected - Remastered")
    # 但括号里是副标题 / 内容说明时不该被当噪音删掉
    assert key("Keith Jarrett", "Standards Live") != key("Keith Jarrett", "Standards Live (Paris)")


def test_swapped_fields_are_a_different_key():
    """the_classic_review 真实的对调拆分：字段反了必须是另一张'专辑'——身份在上游就得拆对。"""
    assert key("Review: Hope in Shadow", "Sheku Kanneh-Mason, Cello") != key(
        "Sheku Kanneh-Mason", "Hope in Shadow")


def test_various_artists_and_collab_order():
    assert norm_artist("Various Artists") == norm_artist("VARIOUS artists") == norm_artist("Various")
    # 真实条目：'Bibio & Dorian Concept' 这类合作署名，顺序与连接词不该影响身份
    assert norm_artist("Bibio & Dorian Concept") == norm_artist("Dorian Concept and Bibio")
    assert norm_artist("Maurizio Abate & Matteo Ugge") == norm_artist("Matteo Ugge / Maurizio Abate")
    # 但专辑名里的斜杠是曲名的一部分，不拆（真实 EP：'Shy Occult / Laters'）
    assert norm_name("Shy Occult / Laters") == "shy occult laters"


def test_cjk_and_fullwidth_names():
    """mikiki 真实标题：'ゴーストキッド（GHØSTKID）『FOLLOW THE WHITE RABBIT』'。"""
    assert norm_name("ゴーストキッド") == "ゴーストキッド"
    assert norm_name("ｍａｘ　ｃｏｏｐｅｒ") == norm_name("Max Cooper")
    assert key("マックス・クーパー", "fabric presents Max Cooper") != ""


def test_empty_identity_has_no_key():
    assert key("", "") == ""
    assert key("Only Artist", "") == key("Only Artist", "Only Artist")


def test_within_day_merge_keeps_the_dedicated_review():
    """同一天同一张碟：整篇乐评优先于合集里的两句话，另一来源记为'另评'。"""
    full = {"key": key("Goldmund", "The Time It Takes"), "role": "primary", "cn_summary": "长" * 200,
            "source": "Fluid Radio", "url": "https://a/1", "score": 8}
    brief = {"key": key("Goldmund", "The Time It Takes"), "role": "secondary", "cn_summary": "短",
             "source": "A Closer Listen", "url": "https://b/2", "score": 7}
    other = {"key": key("Inventions", "Continuous Portrait"), "role": "primary", "cn_summary": "x",
             "source": "Fluid Radio", "url": "https://c/3", "score": 6}
    kept, merged = within_day_merge([brief, other, full])
    assert merged == 1 and len(kept) == 2
    gold = next(r for r in kept if r["key"] == full["key"])
    assert gold["url"] == "https://a/1" and gold["role"] == "primary"
    assert gold["also_sources"] == [{"source": "A Closer Listen", "url": "https://b/2", "score": 7}]
    assert ROLE_RANK["primary"] < ROLE_RANK["secondary"] < ROLE_RANK["mention"]


# the_classic_review 真实条目：同一张碟在长文前后两段被模型写成的两个专辑名（tests/fixtures/llm 录制）
RAVEL_A = "Daphnis et Chloé / Le sacre du printemps"
RAVEL_B = "Ravel: Daphnis et Chloé – Stravinsky: Le sacre du printemps"


def test_same_release_named_differently_across_chunks_is_one_group():
    """身份键严格相等合不了这两条（实测漏成了两张）：艺人相同、专辑名只是写法不同 → 同一张。"""
    a = {"key": key("Ravel, Stravinsky", RAVEL_A), "album": RAVEL_A}
    b = {"key": key("Ravel, Stravinsky", RAVEL_B), "album": RAVEL_B}
    assert a["key"] != b["key"]
    assert group_by_release([a, b]) == [[a, b]]
    kept, merged = within_day_merge([dict(a, role="primary", cn_summary="长" * 200, source="The Classic Review"),
                                     dict(b, role="primary", cn_summary="短" * 20, source="别的站")])
    assert merged == 1 and kept[0]["album"] == RAVEL_A and kept[0]["aka"] == [RAVEL_B]


def test_fuzzy_grouping_does_not_swallow_neighbouring_releases():
    a = {"key": key("Ravel, Stravinsky", RAVEL_B), "album": RAVEL_B}
    # 只占长名两成词的短名可能是另一张（只收 Daphnis 的唱片）
    alone = {"key": key("Ravel, Stravinsky", "Daphnis et Chloé"), "album": "Daphnis et Chloé"}
    # a_closer_listen 榜单里相邻的两条：专辑名只差一个词，艺人不同
    seasons = {"key": key("Ai Yamamoto", "Seasons"), "album": "Seasons"}
    season_v = {"key": key("The Vegetable Orchestra", "Season V"), "album": "Season V"}
    # 归档库里 Keith Jarrett 的两张不同唱片
    jarrett = {"key": key("Keith Jarrett", "Roma"), "album": "Roma"}
    standards = {"key": key("Keith Jarrett", "Standards Live"), "album": "Standards Live"}
    groups = group_by_release([a, alone, seasons, season_v, jarrett, standards])
    assert [len(g) for g in groups] == [1, 1, 1, 1, 1, 1]
    # 分组保持首次出现的顺序
    assert [g[0] for g in groups] == [a, alone, seasons, season_v, jarrett, standards]
