#!/usr/bin/env python3
"""rec_grammars — 各站点的标题惯例：给 LLM 的提示、抓取线索的清理、可选的确定性拆分。

为什么要有它：旧管线有 20 多份互不相干的拆标题函数（fast-rss-scrape.parse_artist_album
一个函数套 60 个 RSS 站，另有 9 份几乎相同的 split_title / extract_artist_album），
每份都写死"左边是艺人、右边是专辑"。真实后果：The Classic Review 的
'Review: Hope in Shadow – Sheku Kanneh-Mason, Cello' 被拆成 artist='Review: Hope in Shadow'。

v2 里标题的权威解读是 LLM 读正文；本模块只做三件事：
1. grammar_hint()  —— 告诉 LLM "这个站的乐评标题通常长什么样"；
2. apply_grammar() —— 对格式确实稳定的站，给出一个确定性拆分，作为提示的一部分；
3. clean_hints()  —— 清洗抓取器给的线索（如 all_about_jazz 的 artist='By Stan Getz'）。

纪律：一条语法只有在真实 feed 标题上验证过才收录。用
    python3 bin/rec_grammars.py --probe            # 全部 RSS 站的标题形状 + 命中率
    python3 bin/rec_grammars.py --probe --site ID  # 单站，看未命中的样本
拿证据，不要照着几个样本就加规则。拿不准的站宁可不写语法（LLM 照样能读正文）。

纯函数，无 I/O（--probe 除外）。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_SITES_JSON = ROOT / "data" / "sites.json"
_sites_cache: dict | None = None

# 抓取器写的 site_id → sites.json 里的 id（两边不一致的历史遗留）
ALIASES = {"dark_entries": "dark_entries_be"}


@dataclass(frozen=True)
class Grammar:
    """一个站点的标题惯例。"""

    note: str                                             # 给 LLM 的一句话说明
    pattern: re.Pattern | None = None                     # 确定性拆分：命名组 artist / album / label
    exclude_artist: tuple = field(default_factory=tuple)  # 这些"艺人"其实是栏目名
    exclude_album: tuple = field(default_factory=tuple)   # 专辑名含这些词 → 不是乐评（小写）
    strip_prefix: re.Pattern | None = None                # 先剥掉的栏目前缀
    validate: object = None                               # 额外校验 callable(artist, album) -> bool
    kind: str = ""                                        # 'single' 单张乐评 / 'multi' 合集专栏


def _rx(s: str) -> re.Pattern:
    return re.compile(s)


_ARTIST_DASH_ALBUM = r"^(?P<artist>.+?)\s+[–—]\s+(?P<album>.+)$"
_ARTIST_COLON_ALBUM = r"^(?P<artist>[^:：]{2,60}?)\s*[:：]\s*(?P<album>.+)$"
_REVIEW_PREFIX = r"^(?:Album\s+)?Review:\s*"
_YEAR_SUFFIX = r"\s*\((?:19|20)\d{2}\)$"
# 开引号与闭引号是不同字符（U+201C / U+201D），不能用反向引用；闭引号后必须紧跟 "(厂牌)" 或 "- a review"，
# 否则专辑名里的撇号（"Three O'Clock …"）会被当成闭引号提前截断。
_QUOTED_ALBUM = (r"(?P<q>['‘“\"])(?P<album>.+?)[’”']"
                 r"(?=\s*(?:\(|-\s*(?:an?\s+)?(?:review|single|compilation|premiere)))")
# progarchives：艺人是一个或多个"不含小写字母"的词（全大写惯例），"&" 可单独成词
_PROGARTIST_TOKENS = r"(?:[^\sa-z]{2,}|&)(?:\s+(?:[^\sa-z]{2,}|&))*"
_NO_LOWER = lambda artist, album: artist == artist.upper() and any(c.isalpha() for c in artist)  # noqa: E731
# musique_machine 同站还评影碟和书：专辑名里的括号是 "( Blu Ray)"、"( VOD/ DVD)"、"( Book)"（带前导空格）
_NON_MUSIC_FORMAT = re.compile(r"\(\s*(?:dvd|blu\s*ray|uhd|vod|books?)\b[^()]*\)", re.I)
_NO_FILM = lambda artist, album: not _NON_MUSIC_FORMAT.search(album)  # noqa: E731

# 每条都对应 rec_grammars.py --probe 在真实 feed 标题上的实测（2026-12-04）。
# 拿不准的站只写 note（甚至不写）：LLM 读正文才是权威，错误的确定性拆分比没有更糟。
GRAMMARS: dict[str, Grammar] = {
    # ── 格式稳定、有确定性拆分的站 ──────────────────────────────────────────
    "progarchives": Grammar(
        note="乐评标题是 '艺人(全大写) 专辑名 (风格, 年份)'，艺人后面直接跟专辑名，中间没有分隔符。",
        pattern=_rx(r"^(?P<artist>" + _PROGARTIST_TOKENS + r")\s+(?P<album>.+?)\s+\([^()]*,\s*(?:19|20)\d{2}\)$"),
        validate=_NO_LOWER, kind="single",
    ),
    "aquarium_drunkard": Grammar(
        note="乐评标题是 '艺人 :: 专辑'；'Transmissions :: …'、'Bandcamping :: …' 是电台 / 栏目不是乐评。",
        pattern=_rx(r"^(?P<artist>.+?)\s*::\s*(?P<album>.+?)\s*(?:\((?P<label>[^()]+)\))?$"),
        exclude_artist=("transmissions", "bandcamping", "yesterday’s sound", "yesterday's sound"),
        exclude_album=("interview",), kind="single",
    ),
    "igloo_magazine": Grammar(
        note="乐评标题是 '艺人 :: 专辑 (厂牌)'。",
        pattern=_rx(r"^(?P<artist>.+?)\s*::\s*(?P<album>.+?)\s*(?:\((?P<label>[^()]+)\))?$"), kind="single",
    ),
    "ambient_blog": Grammar(
        note="乐评标题是 '艺人 – 专辑'；'DreamScenes – 月份' 是月度合集。",
        pattern=_rx(_ARTIST_DASH_ALBUM), exclude_artist=("dreamscenes", "liminal state"), kind="single",
    ),
    "fluid_radio": Grammar(
        note="乐评标题是 '艺人 – 专辑'。",
        pattern=_rx(_ARTIST_DASH_ALBUM), kind="single",
    ),
    "modern_classical_music": Grammar(
        note="乐评标题是 '艺人 – 专辑'；'In Conversation with …' 是访谈。",
        pattern=_rx(_ARTIST_DASH_ALBUM), kind="single",
    ),
    "the_elite_extremophile": Grammar(
        note="乐评标题是 'Album Review: 艺人 – 专辑'；'Odds & Ends: 日期' 是短评合集。",
        pattern=_rx(_REVIEW_PREFIX + _ARTIST_DASH_ALBUM.lstrip("^")), kind="single",
    ),
    "attn_magazine": Grammar(
        note="乐评标题是 'Review: 艺人 – 专辑'；'Feature: …'、'Crucial Listening #N: …' 不是专辑乐评。",
        pattern=_rx(_REVIEW_PREFIX + _ARTIST_DASH_ALBUM.lstrip("^")), kind="single",
    ),
    "noise_not_music": Grammar(
        note="乐评标题是 'Review: 艺人 – 专辑 (厂牌, 日期)'；'Show Report: …' 是演出现场。",
        pattern=_rx(_REVIEW_PREFIX + _ARTIST_DASH_ALBUM.lstrip("^")), kind="single",
    ),
    "jazzweekly": Grammar(
        note="乐评标题是 '[栏目名…] 艺人: 专辑'，栏目前缀（如 LA STUDS ON VINYL…、****RINGER OF THE WEEK****）不是艺人。",
        pattern=_rx(r"^(?:[^…]{1,60}…|\*+[^*]+\*+)*" + _ARTIST_COLON_ALBUM.lstrip("^")), kind="single",
    ),
    "five_against_four": Grammar(
        note="乐评标题是 '艺人 – 专辑 (年份)'；'HCMF 2026'、'Fermata …' 是音乐节报道。",
        pattern=_rx(r"^(?P<artist>.+?)\s+[–—]\s+(?P<album>.+?)" + _YEAR_SUFFIX), kind="single",
    ),
    "prog_mistress": Grammar(
        note="乐评标题是 '艺人 – 专辑 (年份)'；'Guest Interview: …'、'Live Review: …' 不是专辑乐评。",
        pattern=_rx(r"^(?P<artist>.+?)\s+[–—]\s+(?P<album>.+?)" + _YEAR_SUFFIX), kind="single",
    ),
    "truth_and_lies_music": Grammar(
        note="乐评标题是 \"艺人 '专辑' (厂牌) - a review\"；'- single premiere' 是单曲。",
        pattern=_rx(r"^(?P<artist>.+?)\s+" + _QUOTED_ALBUM
                    + r"\s*(?:\((?P<label>[^()]+)\))?\s*-\s*(?:an?\s+)?"
                      r"(?:review|single\s+premiere|compilation\s+premiere|premiere!?)\s*$"), kind="single",
    ),
    "i_die_you_die": Grammar(
        note="单曲乐评标题是 '艺人, “曲名”'；'Tracks: 日期'、'We Have A Technical N: …' 是栏目。",
        pattern=_rx(r"^(?P<artist>.+?),\s*[“\"](?P<album>.+?)[”\"]$"), kind="single",
    ),
    "bandcamp_daily": Grammar(
        note="乐评标题是 '艺人, “专辑”'。",
        pattern=_rx(r"^(?P<artist>.+?),\s*[“\"](?P<album>.+?)[”\"]$"), kind="single",
    ),
    "rhythm_passport": Grammar(
        note="'Daily Discovery: 艺人 – 专辑' 是单张乐评；'Playlist: …'、'Interview: …'、'Visions of Sound – 月份' 不是。",
        strip_prefix=_rx(r"^Daily\s+D\w*covery:\s*"), pattern=_rx(_ARTIST_DASH_ALBUM), kind="single",
    ),
    "jazz_journal": Grammar(
        note="'JJ 年份/期号: 艺人 – 专辑' 是单张乐评；'Reviewed: 甲 | 乙 | 丙' 是多张唱片的合集专栏。",
        pattern=_rx(r"^JJ\s+\d{2}/\d{2}:\s*" + _ARTIST_DASH_ALBUM.lstrip("^")), kind="single",
    ),
    "hiroyasu_tangerine": Grammar(
        note="标题以 '音楽　：　' 开头的是音乐条目，形如 '艺人 – 专辑' 或 '艺人 \"专辑\" [载体]'；"
             "'書籍　：　' 开头的是书评，不是音乐。",
        strip_prefix=_rx(r"^音楽\s*[:：]\s*"), pattern=_rx(_ARTIST_DASH_ALBUM), kind="single",
    ),
    "musique_machine": Grammar(
        note="乐评标题是 '艺人 — 专辑'；专辑名带 (DVD) / (Blu Ray) 的条目是影评，不是音乐。",
        pattern=_rx(r"^(?P<artist>.+?)\s+—\s+(?P<album>.+)$"), validate=_NO_FILM, kind="single",
    ),
    "mikiki": Grammar(
        note="标题是 '艺人『专辑』一句话简介'，简介里常列_guest / 曲风 / 期数，不是专辑名的一部分。",
        pattern=_rx(r"^(?P<artist>[^『]{1,40}?)『(?P<album>[^』]+)』"), kind="single",
    ),
    # ── 格式不稳定 / 多为新闻或栏目：只给说明，不做确定性拆分 ───────────────
    "the_classic_review": Grammar(
        note="乐评标题形如 'Review: 作曲家 – 作品 – 演奏者/指挥'。专辑填作品名，艺人填作曲家；"
             "演奏者写进 performers。'Year In Review – …' 是年度榜单，不是乐评。",
        kind="single",
    ),
    "all_about_jazz": Grammar(
        note="抓取器给的 artist 线索取自页面署名栏（'By 某乐手'），专辑名可靠。",
        kind="single",
    ),
    "avant_music_news": Grammar(
        note="'某站 Reviews – 日期范围' 是外站乐评汇总的链接帖（合集），'New and Forthcoming Releases from 某厂牌' "
             "是厂牌新片预告；音乐节 / 演出预告是新闻。",
    ),
    "the_quietus": Grammar(
        note="多为新闻式标题（'某艺人 Releases New EP, “…”'、'某演出 Reveals …'），不是 '艺人 – 专辑' 格式。",
    ),
    "a_closer_listen": Grammar(
        note="标题多为 'ACL 2026 ~ …' 的年度 / 季度合集与专栏，合集里每张唱片用 '艺人 ~ 专辑 (厂牌)' 起头。",
        kind="multi",
    ),
    "jazztimes": Grammar(
        note="多为新闻式长标题（'Always a Kinship: New Album …'），冒号前是文章主题不是艺人。",
    ),
    "cinra": Grammar(
        note="综合文化新闻站，大量条目是影视 / 书籍 / 演出预告；『』里的可能是书名或片名而不是专辑。",
    ),
}

_BY_PREFIX = re.compile(r"^by\s+(.+)$", re.IGNORECASE)


def _sites() -> dict[str, dict]:
    global _sites_cache
    if _sites_cache is None:
        try:
            data = json.loads(_SITES_JSON.read_text(encoding="utf-8"))
            _sites_cache = {s["id"]: s for s in data.get("sites", [])}
        except (OSError, json.JSONDecodeError):
            _sites_cache = {}
    return _sites_cache


_SOT_PER_ITEM_ID = re.compile(r"^sot_review_\d+$")


def canonical_site_id(site_id: str) -> str:
    """站点的规范 id：别名表，外加一个真实的历史怪癖——scrape_sea_of_tranquility.py 旧版
    给每条写的是 'sot_review_<id>'（一个站被拆成几十个"站"）。旧抓取产物里还会见到。"""
    sid = str(site_id or "")
    if _SOT_PER_ITEM_ID.match(sid):
        return "sea_of_tranquility"
    return ALIASES.get(sid, sid)


def site_for(site_id: str) -> dict:
    return _sites().get(canonical_site_id(site_id), {})


def clean_hints(site_id: str, artist: str, album: str) -> tuple[str, str]:
    """清洗抓取器给的线索。只做有证据的站点特化清理，不做猜测性拆分。"""
    artist = " ".join(str(artist or "").split())
    album = " ".join(str(album or "").split())
    if canonical_site_id(site_id) == "all_about_jazz":
        m = _BY_PREFIX.match(artist)
        if m:
            artist = m.group(1).strip()
    return artist, album


def apply_grammar(site_id: str, title: str) -> dict | None:
    """格式稳定的站：返回 {'artist', 'album', 'label'?, 'note'}；没有语法或不匹配返回 None。

    宁可不拆也不拆错：栏目名当艺人、影评当专辑、专辑名里带 interview 的一律返回 None。
    """
    g = GRAMMARS.get(canonical_site_id(site_id))
    if not g or not g.pattern or not title:
        return None
    rest = title.strip()
    if g.strip_prefix:
        if not g.strip_prefix.search(rest):
            return None
        rest = g.strip_prefix.sub("", rest, count=1).strip()
    m = g.pattern.search(rest)
    if not m:
        return None
    artist = (m.groupdict().get("artist") or "").strip()
    album = (m.groupdict().get("album") or "").strip()
    label = (m.groupdict().get("label") or "").strip()
    lowered_a, lowered_t = artist.lower(), album.lower()
    if (not artist or not album or len(artist) > 120 or len(album) > 200
            or lowered_a in {x.lower() for x in g.exclude_artist}
            or any(x in lowered_t for x in g.exclude_album)
            or (g.validate is not None and not g.validate(artist, album))):
        return None
    out = {"artist": artist, "album": album, "note": g.note}
    if label:
        out["label"] = label
    return out


def grammar_hint(site_id: str, title: str) -> str:
    """给 LLM 的站点提示：惯例说明 +（能拆时）一个按惯例拆出来的例子。明确标注仅供参考。"""
    g = GRAMMARS.get(canonical_site_id(site_id))
    if not g:
        return ""
    parts = [f"本站乐评标题惯例：{g.note}"]
    split = apply_grammar(site_id, title)
    if split:
        parts.append(f"按惯例拆出来是：艺人=「{split['artist']}」 专辑=「{split['album']}」")
    parts.append("惯例有例外，以正文为准。")
    return " ".join(parts)


def _shape(t: str) -> str:
    if "::" in t:
        return "A :: B"
    if "『" in t or "「" in t:
        return "A『B』"
    if re.search(r"\([^()]*,\s*(?:19|20)\d{2}\)\s*$", t):
        return "… (…, YYYY)"
    if re.search(r"^(?:Review|Reviews|Reviewed)\s*[:：]", t):
        return "Review: …"
    for sep in (" — ", " – ", " - "):
        if sep in t:
            return f"A{sep}B"
    if re.search(r"^[^:：]{1,60}[:：]\s", t):
        return "A: B"
    if re.search(r"[“\"][^”\"]+[”\"]", t):
        return "… “X”"
    return "single"


def probe(site: str | None = None, per_site: int = 25, show: int = 3) -> None:
    """拉取各 RSS 站近期真实标题，统计形状分布与语法命中率。"""
    import feedparser

    sites = [s for s in json.loads(_SITES_JSON.read_text(encoding="utf-8"))["sites"] if s.get("rss_url")]
    if site:
        sites = [s for s in sites if s["id"] == site]
    for s in sites:
        feed = feedparser.parse(s["rss_url"])
        titles = [t for t in ((e.get("title") or "").strip() for e in feed.entries[:per_site]) if t]
        shapes: dict[str, int] = {}
        for t in titles:
            shapes[_shape(t)] = shapes.get(_shape(t), 0) + 1
        g = GRAMMARS.get(s["id"])
        if g and g.pattern:
            hit = sum(1 for t in titles if apply_grammar(s["id"], t))
            tag = f"命中 {hit}/{len(titles)}"
        else:
            tag = "仅提示" if g else "无语法"
        print(f"\n## {s['id']} ({len(titles)} 条) {tag}")
        print("   形状:", dict(sorted(shapes.items(), key=lambda kv: -kv[1])))
        for t in titles[:show]:
            sp = apply_grammar(s["id"], t)
            mark = f"  → [{sp['artist']}] / [{sp['album']}]" if sp else ""
            print(f"   - {t[:110]}{mark}")


def main(argv: list[str] | None = None) -> int:
    import argparse
    import sys

    ap = argparse.ArgumentParser(description="站点标题语法：探针 / 自检")
    ap.add_argument("--probe", action="store_true", help="拉取各 RSS 站近期真实标题，统计形状与语法命中率")
    ap.add_argument("--site", help="只看一个站（sites.json 里的 id）")
    ap.add_argument("--per-site", type=int, default=25, help="每站取多少条近期标题（默认 25）")
    ap.add_argument("--show", type=int, default=3, help="每站打印几条样本（默认 3）")
    args = ap.parse_args(argv)
    if not args.probe:
        ap.print_help()
        return 0
    try:
        probe(site=args.site, per_site=args.per_site, show=args.show)
    except ImportError:
        print("需要 feedparser：用仓库 venv 的 python 运行", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
