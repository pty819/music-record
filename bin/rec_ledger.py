#!/usr/bin/env python3
"""rec_ledger — 跨日台账：哪些文章推过、哪些发行推过（当时的分 / 角色）。

为什么要它：旧管线的跨天去重只有 URL 一级（build_archive_db.py 用正则解析 markdown 的
### 标题行来重建 data/music_archive.db）。同一个 URL 不再入账，但同一张专辑换个站点、
换个写法就又算一张新碟；账本是个落盘的 db，缺一天就要等全量重建自愈。

v2 的台账每次运行都从仓库里的成品重建，不落盘、不缓存：
  recommend/YYYY/MM/YYYY-MM-DD.json  v2 日报的结构化旁车（发行带身份键、角色、分数）
  recommend/YYYY/MM/YYYY-MM-DD.md    没有旁车的旧日报，按 ### 标题行解析

有什么成品就有什么台账，和 origin 上的内容天然一致。

查询：
  ledger.seen_url(url)                这篇文章之前推过没有
  ledger.prior(artist, album)         这张发行之前推过没有：身份键相等，或同艺人只是写法不同
                                      （rec_identity.same_key），或旧日报里没拆出艺人的整行标题
要不要因此压掉一张发行，规则在 rec_render.assemble_day 里。

命令行：python3 bin/rec_ledger.py --artist "Harold Budd" --album "La Bella Vista"
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from rec_identity import norm_artist, release_key, same_key
from rec_text import norm_match

ROOT = Path(__file__).resolve().parent.parent
_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})$")
_HEADING = re.compile(r"^### (.+)$", re.M)
_SCORE = re.compile(r"\*\*评分\*\*: (\d+)/10")
_SOURCE = re.compile(r"\*\*来源\*\*: \[(.+?)\]\((.+?)\)")
_MAX_LIST = 6


@dataclass
class Pick:
    """一张发行在台账里的累计记录。"""
    key: str
    artist: str
    album: str
    first_date: str
    last_date: str
    best_score: int | None = None
    last_score: int | None = None
    last_role: str = ""
    sources: list[str] = field(default_factory=list)
    urls: list[str] = field(default_factory=list)
    legacy: bool = False      # 来自旧日报的标题行：没有角色信息，身份是按 "专辑 — 艺人" 猜的


class Ledger:
    def __init__(self) -> None:
        self.urls: set[str] = set()
        self.picks: dict[str, Pick] = {}
        self.by_artist: dict[str, list[tuple[str, Pick]]] = {}
        self.flat: dict[str, list[Pick]] = {}   # 旧日报里没拆出艺人的标题 → 归一化整行
        self.days = 0
        self.legacy_days = 0

    # ── 构建 ───────────────────────────────────────────────

    def add(self, d: str, artist: str, album: str, *, score: int | None = None, role: str = "primary",
            source: str | None = None, url: str | None = None, legacy: bool = False,
            title_raw: str = "") -> None:
        key = release_key(artist, album)
        if not key:
            return
        p = self.picks.get(key)
        if p is None:
            p = Pick(key=key, artist=artist, album=album, first_date=d, last_date=d, legacy=legacy)
            self.picks[key] = p
            a = key.split(" ∵ ", 1)[0]
            if a and a != "various artists":
                self.by_artist.setdefault(a, []).append((key, p))
            if legacy and not artist:
                f = norm_match(title_raw or album)
                if len(f) >= 6:
                    self.flat.setdefault(f, []).append(p)
        p.first_date, p.last_date = min(p.first_date, d), max(p.last_date, d)
        if score is not None:
            p.best_score = score if p.best_score is None else max(p.best_score, score)
        p.last_score, p.last_role = score, role
        for lst, v in ((p.sources, source), (p.urls, url)):
            if v and v not in lst:
                lst.append(v)
                del lst[:-_MAX_LIST]

    def add_url(self, url: str | None) -> None:
        if url:
            self.urls.add(_norm_url(url))

    # ── 查询 ───────────────────────────────────────────────

    def seen_url(self, url: str | None) -> bool:
        return bool(url) and _norm_url(url) in self.urls

    def prior(self, artist: str, album: str) -> Pick | None:
        """这张发行之前推过没有：返回最早推过的那一次。

        三种对法都找，取最早的——"首次推荐"的日期要准，抑制规则也要看最早那次的实质
        （后来只在合集里被再次列名，不能把"早就推过"这件事洗掉）：
          1. 身份键相等
          2. 同艺人、专辑名只是写法不同（rec_identity.same_key）
          3. 旧日报把 "Harold Budd :: La Bella Vista" 整行当成了专辑名（没有艺人字段）：
             把 v2 的"艺人 + 专辑"压成同一形式去对
        只认艺人对得上的：专辑名相同但艺人不同不算。
        """
        key = release_key(artist, album)
        if not key:
            return None
        hits: list[Pick] = []
        p = self.picks.get(key)
        if p is not None:
            hits.append(p)
        for cand_key, cand in self.by_artist.get(norm_artist(artist), []):
            if same_key(key, cand_key) and cand not in hits:
                hits.append(cand)
        for flat in (norm_match(f"{artist} {album}"), norm_match(f"{album} {artist}")):
            for cand in self.flat.get(flat, []):
                if cand not in hits:
                    hits.append(cand)
        return min(hits, key=lambda x: (x.first_date, x.legacy)) if hits else None

    def stats(self) -> dict:
        return {"days": self.days, "legacy_days": self.legacy_days, "picks": len(self.picks),
                "legacy_picks": sum(1 for p in self.picks.values() if p.legacy), "urls": len(self.urls)}


def _norm_url(url: str) -> str:
    from url_norm import normalize_url
    return normalize_url(url)


def _add_sidecar(led: Ledger, d: str, doc: dict) -> None:
    # 发行、提及、文章的 URL 都是"这篇文章处理过了"的证据：同一篇下次不再调 LLM
    for r in doc.get("releases") or []:
        led.add(d, r.get("artist") or "", r.get("album") or "", score=r.get("score"), role=r.get("role") or "primary",
                source=r.get("source"), url=r.get("url"))
        for o in r.get("also_sources") or []:
            led.add(d, r.get("artist") or "", r.get("album") or "", score=o.get("score"), role=r.get("role") or "primary",
                    source=o.get("source"), url=o.get("url"))
    for m in doc.get("mentions") or []:
        led.add(d, m.get("artist") or "", m.get("album") or "", role="mention",
                source=m.get("source"), url=m.get("url"))
    for x in (doc.get("releases") or []) + (doc.get("mentions") or []) + (doc.get("articles") or []):
        for o in [x] + (x.get("also_sources") or []):
            led.add_url(o.get("url"))


def _add_legacy(led: Ledger, d: str, text: str) -> None:
    """旧日报（或没有旁车的日报）：### 标题行 + **评分** + **来源**。"""
    # 带捕获组的 split：[前言, 标题1, 正文1, 标题2, 正文2, …]
    parts = _HEADING.split(text)
    for heading, rest in zip(parts[1::2], parts[2::2]):
        heading = heading.strip()
        if not heading:
            continue
        m = re.match(r"^(.*?)\s+—\s+(.*)$", heading)
        album, artist = (m.group(1).strip(), m.group(2).strip()) if m else (heading, "")
        if artist:
            # all_about_jazz 抓取器把署名整段当艺人："By Stan Getz — …"（真实日报 2026-12-02 / 12-04）。
            # 去掉开头的 By，才能和 v2 抽出来的 "Stan Getz" 对上。
            artist = re.sub(r"^by\s+", "", artist, flags=re.I)
        score = _SCORE.search(rest)
        src = _SOURCE.search(rest)
        url = src.group(2).strip() if src else None
        led.add_url(url)
        led.add(d, artist, album, score=int(score.group(1)) if score else None, role="primary",
                source=src.group(1).strip() if src else None, url=url,
                legacy=True, title_raw=heading)


def build_ledger(root: Path, before: date, log=None) -> Ledger:
    """从 root/recommend/ 重建 before 之前（不含当天）的台账。读不了的文件跳过并计数。"""
    led = Ledger()
    rec_dir = Path(root) / "recommend"
    bad = 0
    for path in sorted(rec_dir.glob("**/*.md")):
        m = _DATE_RE.search(path.stem)      # 用 stem：文件名本身以 .md 结尾，匹配不到日期
        if not m:
            continue
        if date.fromisoformat(m.group(1)) >= before:
            continue
        d = m.group(1)
        side = path.with_suffix(".json")
        doc = None
        if side.exists():
            try:
                loaded = json.loads(side.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                loaded = None
            if isinstance(loaded, dict) and loaded.get("schema") == 2:
                doc = loaded
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            bad += 1
            continue
        if doc is not None:
            _add_sidecar(led, d, doc)
            led.days += 1
        else:
            _add_legacy(led, d, text)
            led.days += 1
            led.legacy_days += 1
    if bad and log:
        log(f"ledger: {bad} 份日报读不出来，已跳过。")
    if not led.days and log:
        # 台账为空意味着跨日去重整体失效（同一批旧文章每天重新入账）。根目录指错时就是这个症状，
        # 必须说出来，不能让管道带着一个空台账安静地跑完。
        log(f"⚠ 台账为空：{rec_dir}/ 下没有 {before.isoformat()} 之前的日报。"
            f"如果仓库里本来有日报，检查 ROOT 是否指对了。")
    return led


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="跨日台账：重建并查询（只读，不调 LLM）")
    ap.add_argument("--root", default=str(ROOT), help="仓库根目录（默认按脚本位置推断）")
    ap.add_argument("--before", help="只算这一天之前的（YYYY-MM-DD，默认今天）")
    ap.add_argument("--artist", help="查这张发行之前推过没有")
    ap.add_argument("--album")
    ap.add_argument("--url", help="查这篇文章之前推过没有")
    args = ap.parse_args(argv)
    from datetime import datetime
    from zoneinfo import ZoneInfo

    before = date.fromisoformat(args.before) if args.before else datetime.now(ZoneInfo("Asia/Shanghai")).date()
    led = build_ledger(Path(args.root), before, log=print)
    print(json.dumps(led.stats(), ensure_ascii=False))
    if args.url:
        print(f"seen_url: {led.seen_url(args.url)}")
    if args.artist is not None or args.album is not None:
        p = led.prior(args.artist or "", args.album or "")
        if p is None:
            print("prior: 没推过")
        else:
            print(f"prior: 首次 {p.first_date} 最近 {p.last_date} 最高 {p.best_score} 最近角色 {p.last_role}"
                  f"{'（旧日报）' if p.legacy else ''} 来源 {' | '.join(p.sources)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
