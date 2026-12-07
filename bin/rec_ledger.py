#!/usr/bin/env python3
"""rec_ledger — 跨日台账：哪些文章推过、哪些发行推过（当时的分 / 角色）。

台账有两个来源，合起来用：
  data/music_ledger.db                 本地的 SQLite，不进仓库。v2 日报 push 成功后，daily_pipeline 把当天的
                                       发行（艺人 + 专辑、角色、分数、来源）、合集提及、文章 URL 结构化地记进去
  recommend/YYYY/MM/YYYY-MM-DD.md       库里没有记录的日子（v1 时代的旧日报；库丢了的时候也包括 v2 的日子），
                                       按 ### 标题行解析

为什么是本地库：v1 的管线就是这么做的（data/music_archive.db，不进 git，跨天账本）。v2 上线时改成了每次从
日报旁边的 json 旁车重建，用户 2026-12-07 否掉——json 是一次性的中间产物，做完 markdown 就不该留
（「之前我们不是有个本地的sqlite，不追踪不上库的，用它来做去重的吗」）。现在 json 不再生成，结构化的身份
落在库里；日报 markdown 是唯一的成品。旧库 music_archive.db 的结构按"标题整行"认专辑、分不出艺人和专辑名，
所以没有沿用它，另建了这一个；旧库文件 2026-12-07 按用户要求删除（36 MB，12-04 之后没人用，`python3 bin/build_archive_db.py` 可重建），build_archive_db.py 保留。

库不在了也不坏事：那几天退回按标题行解析，只是身份没那么准（同艺人换写法认不出、合集提及和新闻文章的 URL
不进台账）。库只记 push 成功的日子——没发出去的报告不进台账，不会压掉之后真正发得出去的推荐。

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
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from rec_identity import norm_artist, release_key, same_key
from rec_text import norm_match

ROOT = Path(__file__).resolve().parent.parent
DB_NAME = "music_ledger.db"
_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})$")
_HEADING = re.compile(r"^### (.+)$", re.M)
_SCORE = re.compile(r"\*\*评分\*\*: (\d+)/10")
_SOURCE = re.compile(r"\*\*来源\*\*: \[(.+?)\]\((.+?)\)")
_MAX_LIST = 6

_SCHEMA = """
CREATE TABLE IF NOT EXISTS ledger_days (
    date TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS ledger_releases (
    date      TEXT NOT NULL,
    seq       INTEGER NOT NULL,          -- 当天入账的先后：台账按这个顺序重放
    artist    TEXT NOT NULL DEFAULT '',
    album     TEXT NOT NULL,
    score     INTEGER,
    role      TEXT NOT NULL DEFAULT 'primary',
    source    TEXT,
    url       TEXT,
    PRIMARY KEY (date, seq)
);
CREATE TABLE IF NOT EXISTS ledger_urls (
    date TEXT NOT NULL,
    url  TEXT NOT NULL,                  -- 规范化之后
    PRIMARY KEY (date, url)
);
"""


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
        self.legacy_days = 0                    # 其中按日报 markdown 解析出来的天数
        self.db_days = 0                        # 其中从本地台账库读出来的天数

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
        return {"days": self.days, "legacy_days": self.legacy_days, "db_days": self.db_days,
                "picks": len(self.picks), "legacy_picks": sum(1 for p in self.picks.values() if p.legacy),
                "urls": len(self.urls)}


def _norm_url(url: str) -> str:
    from url_norm import normalize_url
    return normalize_url(url)


def db_path(root: Path) -> Path:
    return Path(root) / "data" / DB_NAME


# ── 本地台账库 ─────────────────────────────────────────────


def day_rows(day: dict) -> tuple[list[tuple], list[str]]:
    """当天视图 → (发行行, 文章 URL)。发行、提及、文章的 URL 都是"这篇文章处理过了"的证据：同一篇下次不再调 LLM。

    低分与重复的发行也在内——明天它们也在台账里。行的先后就是入账的先后。
    """
    rel = list(day.get("releases") or []) + list(day.get("repeats") or []) + list(day.get("low") or [])
    rows: list[tuple] = []
    urls: list = []
    for r in rel:
        artist, album, role = r.get("artist") or "", r.get("album") or "", r.get("role") or "primary"
        others = r.get("also_sources") or []
        rows.append((artist, album, r.get("score"), role, r.get("source"), r.get("url")))
        for o in others:
            rows.append((artist, album, o.get("score"), role, o.get("source"), o.get("url")))
        urls += [r.get("url")] + [o.get("url") for o in others]
    for g in day.get("mention_groups") or []:
        urls.append(g.get("url"))
        for m in g["items"]:
            if m.get("key"):
                rows.append((m["artist"], m["album"], None, "mention", g.get("source"), g.get("url")))
    urls += [a.get("url") for a in day.get("articles") or []]
    return rows, urls


def _write(path: Path, d: str, rows: list[tuple], urls: list) -> None:
    con = sqlite3.connect(path, timeout=30)
    try:
        with con:
            con.executescript(_SCHEMA)
            for table in ("ledger_days", "ledger_releases", "ledger_urls"):
                con.execute(f"DELETE FROM {table} WHERE date = ?", (d,))
            con.execute("INSERT INTO ledger_days (date) VALUES (?)", (d,))
            con.executemany(
                "INSERT INTO ledger_releases (date, seq, artist, album, score, role, source, url) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [(d, i, *row) for i, row in enumerate(rows)])
            con.executemany("INSERT OR IGNORE INTO ledger_urls (date, url) VALUES (?, ?)",
                            [(d, u) for u in map(_norm_url, urls) if u])
    finally:
        con.close()


def record_day(root: Path, day: dict) -> int:
    """把一天的日报记进本地台账库（同一天已有记录就整天的换掉）。只在报告 push 成功之后调用。

    返回记进去的发行 / 提及行数。文件坏掉（不是合法的 SQLite）时把它挪到一旁重建——
    旧日子照样从日报 markdown 解析，不至于让之后每一天都记不上。
    """
    d = day.get("date")
    if not d:
        raise ValueError("day['date'] 为空，不知道该记哪一天")
    rows, urls = day_rows(day)
    path = db_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        _write(path, d, rows, urls)
    except sqlite3.DatabaseError:
        path.replace(path.with_name(f"{path.name}.corrupt-{datetime.now().strftime('%Y%m%dT%H%M%S')}"))
        _write(path, d, rows, urls)
    return len(rows)


def _db_records(path: Path, before: date, log=None) -> dict[str, dict]:
    """库里的记录按日期分组：{日期: {"rows": [(艺人, 专辑, 分, 角色, 来源, URL), …], "urls": […]}}，只取 before 之前的。

    库读不出来就当空的，并说明——这一次按日报 markdown 重建，不中断运行。
    """
    if not path.exists():
        return {}
    try:
        con = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=30)
        try:
            out = {d: {"rows": [], "urls": []} for (d,) in con.execute("SELECT date FROM ledger_days")
                   if d < before.isoformat()}
            for d, *row in con.execute(
                    "SELECT date, artist, album, score, role, source, url FROM ledger_releases ORDER BY date, seq"):
                if d in out:
                    out[d]["rows"].append(tuple(row))
            for d, u in con.execute("SELECT date, url FROM ledger_urls WHERE date < ? ORDER BY date, rowid",
                                    (before.isoformat(),)):
                if d in out:
                    out[d]["urls"].append(u)
        finally:
            con.close()
        return out
    except (sqlite3.Error, ValueError) as e:
        if log:
            log(f"⚠ 台账库读不出来（{path}：{e}），这一次按日报 markdown 重建，库里的记录没有用上。")
        return {}


def _add_legacy(led: Ledger, d: str, text: str) -> None:
    """旧日报（或库里没有记录的日报）：### 标题行 + **评分** + **来源**。"""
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
    """before 之前（不含当天）的台账，按日期从头到尾重放：库里有记录的日子读库，其余日子解析当天的日报 markdown。"""
    led = Ledger()
    db = _db_records(db_path(root), before, log)
    rec_dir = Path(root) / "recommend"
    markdowns: dict[str, list[str]] = {}        # 库里没有记录的日期 → 当天日报的正文（同一天多份就都算）
    bad = 0
    for path in sorted(rec_dir.glob("**/*.md")):
        m = _DATE_RE.search(path.stem)      # 用 stem：文件名本身以 .md 结尾，匹配不到日期
        if not m:
            continue
        d = m.group(1)
        if date.fromisoformat(d) >= before or d in db:
            continue                        # 库里记过的日子以库为准（结构化身份），那天的 markdown 不再解析
        try:
            markdowns.setdefault(d, []).append(path.read_text(encoding="utf-8"))
        except OSError:
            bad += 1
    # ⚠️ 必须按日期重放，不能先把库里的放完再放旧日报。"最近一次的分 / 角色"取的是最后一次 add：
    # 同一张碟先出现在旧日报里、后来又被评过（库里有记录），顺序反了就会把"最近一次"取成旧的那次，
    # "旧日报"标记和来源的先后也跟着错。2026-12-07 上线时实测：195 天里有 14 张碟因此对不上。
    for d in sorted(set(db) | set(markdowns)):
        if d in db:
            for artist, album, score, role, source, url in db[d]["rows"]:
                led.add(d, artist, album, score=score, role=role, source=source, url=url)
            led.urls.update(db[d]["urls"])
            led.days += 1
            led.db_days += 1
        else:
            for text in markdowns[d]:
                _add_legacy(led, d, text)
                led.days += 1
                led.legacy_days += 1
    if bad and log:
        log(f"ledger: {bad} 份日报读不出来，已跳过。")
    if not led.days and log:
        # 台账为空意味着跨日去重整体失效（同一批旧文章每天重新入账）。根目录指错时就是这个症状，
        # 必须说出来，不能让管道带着一个空台账安静地跑完。
        log(f"⚠ 台账为空：{rec_dir}/ 下没有 {before.isoformat()} 之前的日报，{db_path(root)} 里也没有记录。"
            f"如果仓库里本来有日报，检查 ROOT 是否指对了。")
    return led


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="跨日台账：本地库 + 日报 markdown，重建并查询（只读，不调 LLM）")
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
