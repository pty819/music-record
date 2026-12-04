#!/usr/bin/env python3
"""rec_ingest — 抓取产物 → Article（一篇文章一条记录）。

这是抓取层与 LLM 之间的唯一接缝，也是 v2 推翻旧前提的地方：

- 旧 schema 没有 `title`：RSS 的整条标题落在 `album`、拆出来的前半截落在 `artist`。
  于是 `album` 字段混装了三种东西（专辑名 / 文章标题 / 正文首行），下游谁也分不清。
- v2 的 Article 同时带原始 `title` 和抓取器的拆分结果（`hint_artist` / `hint_album`）。
  hint 只是线索：20 多个抓取器各有各的拆法，对调、带栏目前缀的都有，绝不当结论用。
- 标题被旧抓取器拆丢时，试着从 WordPress feed 页脚（"The post X first appeared on Y."）找回。

合并规则与旧 merge_scraped.py 一致：rss_merged.json + *_reviews.json，按规范化 URL
去重（RSS 在前优先），这样 URL 变体（utm / http-https / 尾斜杠）只送一次 LLM。

纯函数 + 读文件，不联网、不调 LLM。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from rec_grammars import canonical_site_id, clean_hints, grammar_hint, site_for
from rec_text import html_to_text, strip_feed_boilerplate, title_from_feed_footer
from url_norm import item_key, normalize_url

SCHEMA = 2
_PLACEHOLDERS = {"", "unknown", "[unknown]", "未知专辑", "n/a", "none", "untitled", "-", "—", "null"}
_PRODUCT_PRICE = re.compile(r"£\d+\.\d{2}")
_GENERIC_SPAM = (
    "casinos not on gamstop", "non gamstop casino", "non-gamstop casino",
    "online gambling platform", "online betting platform",
)
_GAMBLING = ("gamstop", "casino", "betting", "wagering", "gambling")


def _clean(s: str) -> str:
    s = " ".join(str(s or "").split())
    return "" if s.lower() in _PLACEHOLDERS else s


def is_spam(item: dict) -> str | None:
    """商品页 / 博彩 SEO 污染的确定性预过滤，省一次 LLM 调用。规则原样搬自旧管线（实测得出）。

    返回原因字符串（写入 meta.filter_breakdown），非垃圾返回 None。
    """
    text = ("\n".join([str(item.get("body") or ""), str(item.get("excerpt") or ""),
                       str(item.get("title") or ""), str(item.get("album") or "")])).lower()
    site_id = (item.get("site_id") or "").lower()
    # 1) boomkat 商品页：三个特征同时命中
    if "mp3 release" in text and _PRODUCT_PRICE.search(text) and "add to crate" in text:
        return "product_page"
    # 2) fluid_radio 博彩污染（站点特化，先于通用规则）
    if site_id == "fluid_radio" and any(k in text for k in _GAMBLING):
        return "spam_fluid_radio"
    # 3) 通用赌博推广
    if any(s in text for s in _GENERIC_SPAM):
        return "spam_generic"
    return None


def to_article(item: dict) -> dict:
    """一条抓取产物 → Article。"""
    key = item_key(item)
    site_id = canonical_site_id(" ".join(str(item.get("site_id") or "").split()))
    cfg = site_for(site_id)
    title = _clean(item.get("title"))
    artist = _clean(item.get("artist"))
    album = _clean(item.get("album"))
    raw_body = str(item.get("body") or "")
    text, _ = strip_feed_boilerplate(html_to_text(raw_body or item.get("excerpt") or ""))

    title_source = ""
    if title:
        title_source = "title"                       # 抓取器保留了原始标题
    elif not artist and album:
        title, title_source = album, "album"         # 旧抓取器拆不动 → 整条标题落在 album
        artist = album = ""                          # 这不是专辑名，不能当线索
    else:
        found = title_from_feed_footer(html_to_text(raw_body))
        if found:
            title, title_source = found, "footer"    # 拆丢了，从 feed 页脚找回
    hint_artist, hint_album = clean_hints(site_id, artist, album)
    if not title and hint_artist and hint_album:
        # 旧抓取器没留标题，但艺人、专辑是列表页上分开的两个字段（All About Jazz、Boomkat）：
        # 拼一个给 LLM 和资讯栏目用，线索照旧
        title, title_source = f"{hint_artist} — {hint_album}", "fields"
    spam = is_spam(item)
    return {
        "key": key,
        "url": str(item.get("url") or ""),
        "site_id": site_id,
        "source": str(item.get("source") or cfg.get("name") or site_id),
        "pub_date": str(item.get("pub_date") or ""),
        "title": title,
        "title_source": title_source,
        "hint_artist": hint_artist,
        "hint_album": hint_album,
        "hint_note": grammar_hint(site_id, title),
        "text": text,
        "text_chars": len(text),
        "tags": item.get("tags") or "",
        "crawl_status": item.get("crawl_status") or "",
        "archive_pick": bool(cfg.get("archive_source")),
        "prefilter": f"spam:{spam}" if spam else None,
    }


def _identity(item: dict) -> tuple[str, str]:
    return (_clean(item.get("artist")), _clean(item.get("album")))


def merge_same_url(group: list[dict]) -> dict:
    """同一个 URL 的多条抓取产物并成一条。

    两种真实情况：
    - 同一篇出现在两个来源文件里（RSS 摘要 + 站点全文，mikiki 每篇都是两条）：取正文最长的那条。
    - point_of_departure 的合集页被它自己的抓取器拆成 N 条共用一个 URL 的条目，每段乐评一条
      （2026-12-04 实测：PoD96MoreMoments2.html × 5）。只按 URL 去重会丢掉后 4 段。
      这里把各段的"艺人 — 专辑"写回段首再拼成一篇，让它成为一篇普通的合集文章，由 LLM 拆成 N 张发行。
    """
    if len({_identity(i) for i in group}) <= 1:
        return max(group, key=lambda i: len(str(i.get("body") or "")))
    base = dict(group[0])
    parts: list[str] = []
    for i in group:
        body = str(i.get("body") or "").strip()
        if not body or body in parts:
            continue
        head = " — ".join(x for x in _identity(i) if x)
        parts.append(f"{head}\n\n{body}" if head else body)
    base["body"] = "\n\n".join(parts)
    base["excerpt"] = parts[0][:500] if parts else ""
    base["artist"] = base["album"] = ""      # 一篇里有好几张：抓取器拆出来的单个名字不能当线索
    return base


def load_sources(date_dir: Path) -> tuple[list[dict], dict[str, int]]:
    """读一个日期目录下的全部抓取产物，按规范化 URL 合并。返回 (条目, 各文件条数)。"""
    base = Path(date_dir)
    files = [base / "rss_merged.json"] + sorted(base.glob("*_reviews.json"))
    items: list[dict] = []
    counts: dict[str, int] = {}
    for fp in files:
        try:
            if not fp.is_file() or fp.stat().st_size < 5:
                continue
            raw = json.loads(fp.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            continue
        batch = raw.get("items") if isinstance(raw, dict) else raw if isinstance(raw, list) else None
        if not isinstance(batch, list):
            continue
        kept = []
        for it in batch:
            if not isinstance(it, dict):
                continue
            it = dict(it)
            if not it.get("site_id"):
                it["site_id"] = "rss_merged" if fp.name == "rss_merged.json" else fp.stem[: -len("_reviews")]
            kept.append(it)
        if kept:
            items.extend(kept)
            counts[fp.name] = len(kept)

    grouped: dict[str, list[dict]] = {}
    out: list[dict] = []
    for it in items:
        url = str(it.get("url") or "")
        if url:
            grouped.setdefault(normalize_url(url), []).append(it)
        else:
            out.append(it)
    for group in grouped.values():
        out.append(group[0] if len(group) == 1 else merge_same_url(group))
    out.sort(key=lambda r: str(r.get("pub_date") or ""), reverse=True)
    return out, counts


def build_articles(date_dir: Path) -> dict:
    """日期目录 → {"meta": {...}, "articles": [Article...]}，每个文章身份键只出现一次。"""
    items, counts = load_sources(date_dir)
    articles: list[dict] = []
    seen: set[str] = set()
    for it in items:
        a = to_article(it)
        if not a["key"] or a["key"] in seen:
            continue
        seen.add(a["key"])
        articles.append(a)
    return {"meta": {"schema": SCHEMA, "total": len(articles), "merged_from": counts}, "articles": articles}
