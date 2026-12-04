"""rec_grammars 的测试。每个用例的标题都是 2026-12-04 探针从真实 feed 里拉下来的。"""
from rec_grammars import GRAMMARS, apply_grammar, clean_hints, grammar_hint, site_for


def sp(site, title):
    r = apply_grammar(site, title)
    return None if r is None else (r["artist"], r["album"])


def test_progarchives_uppercase_artist_then_album():
    assert sp("progarchives", "PETER GABRIEL o\\i (Crossover Prog, 2026)") == ("PETER GABRIEL", "o\\i")
    assert sp("progarchives", "MARC RIBOT Marc Ribot's Ceramic Dog: Your Turn (Jazz Rock/Fusion, 2013)") == (
        "MARC RIBOT", "Marc Ribot's Ceramic Dog: Your Turn")
    assert sp("progarchives", "THE CHRONICLES OF FATHER ROBIN The Songs & Tales of Airoea Book 3: "
                              "Magical Chronicle (Ascension) (Symphonic Prog, 2026)") == (
        "THE CHRONICLES OF FATHER ROBIN",
        "The Songs & Tales of Airoea Book 3: Magical Chronicle (Ascension)")
    assert sp("progarchives", "RING VAN MÖBIUS Commissioned Works Pt II - Six Drops of Poison (Symphonic Prog, 2023)") == (
        "RING VAN MÖBIUS", "Commissioned Works Pt II - Six Drops of Poison")


def test_double_colon_sites_split_and_exclude_columns():
    assert sp("aquarium_drunkard", "Harold Budd :: La Bella Vista") == ("Harold Budd", "La Bella Vista")
    assert sp("aquarium_drunkard", "Erasmo Carlos :: Carlos, Erasmo (1971)") == ("Erasmo Carlos", "Carlos, Erasmo")
    # 真实栏目 / 访谈：宁可不拆
    assert sp("aquarium_drunkard", "Transmissions :: Le Guess Who?") is None
    assert sp("aquarium_drunkard", "Bandcamping :: Winter 2026") is None
    assert sp("aquarium_drunkard", "Teodros Makonnen :: The Aquarium Drunkard Interview") is None
    assert sp("aquarium_drunkard", "Yesterday’s Sound :: Madlib’s Infinite World of Jazz") is None   # 栏目
    assert sp("aquarium_drunkard", "David Axelrod :: S/T") == ("David Axelrod", "S/T")
    assert sp("aquarium_drunkard", "The Aquarium Drunkard Show: SIRIUS/XMU (7pm PST, Channel 35)") is None


def test_igloo_label_is_separated_from_album():
    r = apply_grammar("igloo_magazine", "Clima :: Healing Patterns (appendix.files)")
    assert (r["artist"], r["album"], r["label"]) == ("Clima", "Healing Patterns", "appendix.files")
    r2 = apply_grammar("igloo_magazine", "Ficture :: Tart (Single & Remixes) (EC Underground)")
    assert (r2["album"], r2["label"]) == ("Tart (Single & Remixes)", "EC Underground")
    assert sp("igloo_magazine", "A Galaxy Between Musical Cues") is None          # 专题，不拆


def test_artist_dash_album_sites():
    assert sp("ambient_blog", "Andrew Heath – Collected Light Patterns") == ("Andrew Heath", "Collected Light Patterns")
    assert sp("ambient_blog", "DreamScenes – November 2026") is None               # 月度合集
    assert sp("fluid_radio", "Mike Lazarev – When You Are") == ("Mike Lazarev", "When You Are")
    assert sp("fluid_radio", "Sanctuary Vol. 1 & Vol. 2") is None
    assert sp("modern_classical_music", "Gwenno Morgan – gwreiddiau: The Art of Returning") == (
        "Gwenno Morgan", "gwreiddiau: The Art of Returning")


def test_review_prefix_sites():
    assert sp("noise_not_music", "Review: Simon Whetham – Channelling Location (Zoomin’ Night, Nov 18)") == (
        "Simon Whetham", "Channelling Location (Zoomin’ Night, Nov 18)")
    assert sp("noise_not_music", "Show Report: Negation / Bergsonist (Stone Circle, NYC, Oct 25)") is None
    assert sp("attn_magazine", "Review: Regan Bowering – A Technology Of Feeling") == (
        "Regan Bowering", "A Technology Of Feeling")
    assert sp("attn_magazine", "Crucial Listening #190: Able Noise") is None
    assert sp("the_elite_extremophile", "Album Review: Enslaved – Mið") == ("Enslaved", "Mið")
    assert sp("the_elite_extremophile", "Odds & Ends: November 30, 2026") is None


def test_jazzweekly_column_prefix_is_not_the_artist():
    assert sp("jazzweekly", "Rich Willey: Laid Back Vol. 2 featuring John Swana") == (
        "Rich Willey", "Laid Back Vol. 2 featuring John Swana")
    assert sp("jazzweekly", "LAST TIME AROUND…Keith Jarrett: Roma") == ("Keith Jarrett", "Roma")
    assert sp("jazzweekly", "****RINGER OF THE WEEK****VINTAGE…Steve Davis: Steve Davis Meets Hank Jones, Volume 2") == (
        "Steve Davis", "Steve Davis Meets Hank Jones, Volume 2")
    assert sp("jazzweekly", "Julian Davis Reid : Mercy We Need") == ("Julian Davis Reid", "Mercy We Need")


def test_year_suffix_and_quoted_album_sites():
    assert sp("five_against_four", "Zanov – Green Ray (1976)") == ("Zanov", "Green Ray")
    assert sp("five_against_four", "HCMF 2026") is None
    assert sp("prog_mistress", "Pluck & Rail – Trigger (2016)") == ("Pluck & Rail", "Trigger")
    assert sp("prog_mistress", "Guest Interview: Dario D’Alessandro of Homunculus Res (by Michael Björn)") is None
    r = apply_grammar("truth_and_lies_music", "Ibelisse Guardia Ferragutti & Frank Rosaly 'O' (International Anthem) - a review")
    assert (r["artist"], r["album"], r["label"]) == ("Ibelisse Guardia Ferragutti & Frank Rosaly", "O", "International Anthem")
    assert sp("truth_and_lies_music", "Truth & Lies Party at Movers, Nottingham 27 Nov 2026 - Get tickets here!") is None
    assert sp("i_die_you_die", "Ayria, “13 Stitches”") == ("Ayria", "13 Stitches")
    assert sp("i_die_you_die", "Tracks: November 30th, 2026") is None


def test_prefix_stripping_sites():
    # rhythm_passport 的真实标题里有拼写变体 "Daily Dsicovery"
    assert sp("rhythm_passport", "Daily Dsicovery: Yufu – Scorpio Affair") == ("Yufu", "Scorpio Affair")
    assert sp("rhythm_passport", "Interview: Encantada – Prefiero Ser Arte (November 2026)") is None
    assert sp("jazz_journal", "JJ 11/96: Allan Holdsworth – None Too Soon") == ("Allan Holdsworth", "None Too Soon")
    assert sp("jazz_journal", "Reviewed: Kurt Elling and the WDR Big Band | Asaf Yuria | Eric Dolphy") is None
    assert sp("hiroyasu_tangerine", "音楽　：　Ferial Confine – Meiosis") == ("Ferial Confine", "Meiosis")
    assert sp("hiroyasu_tangerine", "書籍　：　種村季弘") is None                    # 书评不是音乐


def test_films_and_japanese_bracket_titles():
    assert sp("musique_machine", "Hardy Fox — Dead Creature- Orignal Soundtrack") == (
        "Hardy Fox", "Dead Creature- Orignal Soundtrack")
    assert sp("musique_machine", "Apocalypse Bigfoot — Apocalypse Bigfoot (DVD)") is None   # 影评
    # 探针实测抓到的漏网：括号里带前导空格的影碟 / 书（2026-12-04）
    assert sp("musique_machine", "Am I Evil — Am I Evil( Blu Ray)") is None
    assert sp("musique_machine", "Crawlers — Crawlers ( VOD/ DVD)") is None
    assert sp("musique_machine", "Lee \"Scratch\" Perry/ Various — Black Ark( Book)") is None
    assert sp("musique_machine", "Various Artists — The Best of Godzilla 1954-1975") == (
        "Various Artists", "The Best of Godzilla 1954-1975")
    assert sp("mikiki", "ゴーストキッド（GHØSTKID）『FOLLOW THE WHITE RABBIT』元エレクトリック・コールボーイのメンバーらが構築した") == (
        "ゴーストキッド（GHØSTKID）", "FOLLOW THE WHITE RABBIT")


def test_notes_only_sites_never_split():
    assert GRAMMARS["the_classic_review"].pattern is None
    assert sp("the_classic_review", "Review: Hope in Shadow – Sheku Kanneh-Mason, Cello") is None
    assert sp("the_classic_review", "Year In Review – The Best Classical Music Albums, 2026") is None
    hint = grammar_hint("the_classic_review", "Review: Hope in Shadow – Sheku Kanneh-Mason, Cello")
    assert "作曲家" in hint and "以正文为准" in hint


def test_hints_are_marked_as_advisory_and_absent_without_grammar():
    h = grammar_hint("harold", "x") == ""            # 不存在的站
    assert h
    assert grammar_hint("the_quietus", "Burial Releases New EP, ‘Shy Occult / Laters’").startswith("本站乐评标题惯例")
    full = grammar_hint("aquarium_drunkard", "Harold Budd :: La Bella Vista")
    assert "艺人=「Harold Budd」" in full and "专辑=「La Bella Vista」" in full and "惯例有例外" in full


def test_clean_hints_and_site_lookup():
    assert clean_hints("all_about_jazz", "By Stan Getz", " The Sound in San Francisco ") == (
        "Stan Getz", "The Sound in San Francisco")
    assert clean_hints("other_site", "By the End of Tonight", "X") == ("By the End of Tonight", "X")  # 别站不动
    assert site_for("all_about_jazz").get("name") == "All About Jazz"
    assert site_for("fluid_radio").get("archive_source")
    assert site_for("no_such_site") == {}
