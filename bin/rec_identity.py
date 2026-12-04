#!/usr/bin/env python3
"""rec_identity — 发行的身份：艺人 / 专辑名归一化、身份键、同日合并。

为什么要它：旧管线里"一张专辑"就是报告里的一个标题字符串
（build_archive_db.py 按 `###` 标题行去重），于是
`Mere Mortals — Floating Points` 和 `Floating Points, "Mere Mortals"` 算两张，
赌场广告 `BDMBet Casino: …` 的标题也算一张。

v2 的身份键 = 归一化(艺人) ∵ 归一化(专辑)，只有 LLM 抽取并校验通过后才会生成。

纯函数，无 I/O。
"""
from __future__ import annotations

import re
import unicodedata

ROLE_RANK = {"primary": 0, "secondary": 1, "mention": 2}

_DASHES = str.maketrans({
    "—": "-", "–": "-", "‐": "-", "‑": "-", "―": "-", "〜": "-", "～": "-", "~": "-",
})

# 括号里只出现这些词 → 整个括号是版本 / 载体 / 年份噪音，如 "(Deluxe Edition)"、"(CD, Album, 2026)"
_EDITION_WORDS = frozenset("""
deluxe expanded extended remastered remaster reissue reissued remix remixed bonus track tracks
digital download book version edition digipak limited collectors collector anniversary japanese
international import 180g 180gram vinyl lp cd ep single cassette tape streaming stereo mono redux
revisited hq hqcd shm sacd bluray blu ray dvd ltd digisleeve gatefold flac mp3 k2hd
album compilation comp promo advance original soundtrack score ost web
オマケ 特典 初回限定盤 通常盤 完全生産限定盤 リマスター 再発
""".split())

# 只在"结尾且前面还有词"时才剥的版本词，刻意比 _EDITION_WORDS 小，避免吃掉专辑名
_TAIL_WORDS = frozenset("remastered remaster reissue reissued deluxe expanded extended edition version bonus digipak vinyl cd lp ep".split())

_GROUP = re.compile(r"\([^()]*\)|\[[^\[\]]*\]|【[^【】]*】")
_YEAR = re.compile(r"^(?:19|20)\d{2}$")
_WORD = re.compile(r"[\w']+", re.UNICODE)
_TAIL_SEPS = (" - ", " – ", " — ", ": ", " | ")

_VA = {"various artists", "various artist", "various", "va", "v a", "vv aa", "オムニバス", "ヴァリアスアーティスト"}
_COLLAB = re.compile(r"\s+(?:and|&|x|×|with|vs\.?|feat\.?|ft\.?|featuring)\s+|\s*/\s*", re.IGNORECASE)


def _is_noise_phrase(s: str) -> bool:
    tokens = _WORD.findall(s.lower())
    if not tokens:
        return True
    return all(t in _EDITION_WORDS or _YEAR.match(t) or t.isdigit() for t in tokens)


def _strip_noise(s: str) -> str:
    """去掉版本 / 载体 / 年份噪音。括号里只要含一个非噪音词就保留（"(Paris)" 是副标题）。"""
    s = _GROUP.sub(lambda m: " " if _is_noise_phrase(m.group(0)[1:-1]) else m.group(0), s)
    for sep in _TAIL_SEPS:
        if sep in s:
            head, tail = s.rsplit(sep, 1)
            if _is_noise_phrase(tail):
                s = head
    words = s.split()
    while len(words) > 2 and words[-1].lower().strip(",.;") in _TAIL_WORDS:
        words.pop()
    return " ".join(words).strip(" -–—:|,;")


def norm_name(s: str) -> str:
    """专辑名的归一化：破折号 / 引号 / 标点 / 大小写 / 全半角差异全部抹平，去开头 the。"""
    t = _strip_noise(str(s or "").translate(_DASHES))
    t = t.replace("&", " and ")
    t = unicodedata.normalize("NFKC", t).casefold()
    t = "".join(ch if (ch.isalnum() or ch.isspace()) else " " for ch in t)
    words = t.split()
    if len(words) > 1 and words[0] == "the":
        words = words[1:]
    return " ".join(words)


def norm_artist(s: str) -> str:
    """艺人的归一化。在 norm_name 之上再做两件事：
    Various Artists 的各种写法归一；合作署名（& / and / x / /）与顺序无关。
    """
    t = str(s or "").strip().translate(_DASHES)
    if not t:
        return ""
    plain = norm_name(t)
    if plain in _VA:
        return "various artists"
    parts = [p for p in (norm_name(x) for x in _COLLAB.split(t)) if p]
    if 2 <= len(parts) <= 4 and all(len(p) >= 2 for p in parts):
        return "+".join(sorted(set(parts)))
    return plain


def release_key(artist: str, album: str) -> str:
    """发行的身份键。两者都空 → 空串（调用方必须丢弃）。"""
    a = norm_artist(artist)
    t = norm_name(album) or a
    return f"{a} ∵ {t}" if t else ""


def _priority(r: dict) -> tuple:
    return (
        ROLE_RANK.get(r.get("role"), 9),
        -len(r.get("cn_summary") or ""),
        -(r.get("score") or 0),
    )


def same_key(ka: str, kb: str) -> bool:
    """两个身份键是否指同一张发行。

    相等自然是。此外，艺人相同（不是 Various Artists）且专辑名只是写法不同也算：
    同一张碟在长文的不同段、或不同站点，会被写成 "Daphnis et Chloé / Le sacre du printemps" 和
    "Ravel: Daphnis et Chloé – Stravinsky: Le sacre du printemps"（the_classic_review 真实条目）。
    条件：短的那个至少两个词、全部出现在长的里面、且不少于长的一半——
    "Up" 和 "Up (Expanded)" 这种单词名分不清，不合并；"Album One" 和 "Album Two" 不合并。
    """
    if not ka or not kb:
        return False
    if ka == kb:
        return True
    a1, t1 = ka.split(" ∵ ", 1)
    a2, t2 = kb.split(" ∵ ", 1)
    if a1 != a2 or a1 in ("", "various artists"):
        return False
    s1 = {t for t in t1.split() if len(t) >= 2 and not t.isdigit()}
    s2 = {t for t in t2.split() if len(t) >= 2 and not t.isdigit()}
    small, big = (s1, s2) if len(s1) <= len(s2) else (s2, s1)
    return len(small) >= 2 and small <= big and len(small) * 2 >= len(big)


def group_by_release(items: list[dict]) -> list[list[dict]]:
    """把条目（带 key 字段）按"同一张发行"分组：先按身份键，再把只是写法不同的键并进来。
    组与组之间保持首次出现的顺序。没有 key 的条目被丢弃。
    """
    keys: list[str] = []
    for r in items:
        if r.get("key") and r["key"] not in keys:
            keys.append(r["key"])
    parent = {k: k for k in keys}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    by_artist: dict[str, list[str]] = {}
    for k in keys:
        by_artist.setdefault(k.split(" ∵ ", 1)[0], []).append(k)
    for ks in by_artist.values():
        for i, ka in enumerate(ks):
            for kb in ks[i + 1:]:
                if same_key(ka, kb):
                    ra, rb = find(ka), find(kb)
                    if ra != rb:
                        parent[rb] = ra
    groups: dict[str, list[dict]] = {}
    for r in items:
        if r.get("key"):
            groups.setdefault(find(r["key"]), []).append(r)
    return list(groups.values())


def within_day_merge(releases: list[dict]) -> tuple[list[dict], int]:
    """同一天同一张碟只留一条：整篇乐评 > 合集评述 > 提及，再比简评长度。

    被合并掉的来源记进 kept 的 also_sources（报告渲染"另评"），专辑名的其他写法记进 aka。
    """
    kept: list[dict] = []
    merged = 0
    for rs in group_by_release(releases):
        ranked = sorted(rs, key=_priority)
        best = dict(ranked[0])
        best["also_sources"] = [
            {"source": o.get("source"), "url": o.get("url"), "score": o.get("score")}
            for o in ranked[1:]
        ]
        best["aka"] = sorted({o["album"] for o in rs if o.get("album") and o["album"] != best.get("album")})
        merged += len(ranked) - 1
        kept.append(best)
    return kept, merged
