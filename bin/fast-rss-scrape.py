#!/usr/bin/env python3
"""
fast-rss-scrape.py — 并发抓取所有 RSS 站，输出统一 JSON。

用法:
  python3 fast-rss-scrape.py -o rss_merged.json
  python3 fast-rss-scrape.py --days 3 --workers 16
"""

import argparse
import feedparser
import json
import socket
import ssl
import subprocess
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta
from pathlib import Path

socket.setdefaulttimeout(30)

sys.path.insert(0, str(Path(__file__).resolve().parent))
from rec_text import html_to_text  # noqa: E402

SITES_JSON = Path(__file__).resolve().parent.parent / "data" / "sites.json"
DEFAULT_DAYS = 1.5

TAG_MAP = {
    "the_wire": "experimental avant-garde sound art improvisation",
    "the_quietus": "experimental electronic jazz world psych prog",
    "a_closer_listen": "experimental ambient drone field recording",
    "avant_music_news": "experimental weird progressive avant-garde",
    "bandcamp_daily": "experimental electronic world ambient",
    "igloo_magazine": "experimental electronic IDM ambient glitch",
    "icareifyoulisten": "contemporary classical new music",
    "jazztimes": "jazz",
    "sequenza21": "contemporary classical new music",
    "van_magazine": "classical contemporary",
    "rhythm_passport": "world music folk",
    "progarchives": "progressive rock",
    "rest_is_noise_ph": "asian experimental alternative",
    "attn_magazine": "experimental sound art",
    "chain_dlk": "industrial dark ambient glitch avant-garde",
    "hhv_mag": "electronic vinyl culture electroacoustic",
    "new_music_buff": "contemporary electroacoustic",
    "jazz_journal": "jazz",
    "five_against_four": "modern classical electronic experimental",
    "modern_classical_music": "modern classical contemporary",
    "the_classic_review": "classical contemporary",
    "froots": "folk roots world music",
    "prog_mistress": "prog jazz-rock fusion",
    "side_line": "industrial darkwave EBM electro post-punk",
    "post_punk_com": "post-punk goth darkwave industrial synth",
    "i_die_you_die": "industrial EBM goth dark electro post-punk",
    "peek_a_boo_magazine": "alternative underground gothic industrial darkwave",
    "noise_not_music": "experimental avant-garde noise",
    "the_noise_beneath_the_snow": "noise gothic industrial metal dark ambient neofolk",
    "can_this_even_be_called_music": "experimental underground avant-garde",
    "the_elite_extremophile": "progressive experimental avant-garde",
    "heavy_blog_is_heavy": "progressive experimental avant-garde metal noise",
    "record_crates_united": "experimental underground cult",
    "fluid_radio": "electronic ambient experimental",
    "arban": "jazz free improvisation international culture",
    "hosoda_note": "free improvisation avant-garde sound art japanese experimental",
    "hiroyasu_tangerine": "record review experimental avant-garde improvisation",
    "ontomo": "classical contemporary music jazz improvisation world music",
    "freude": "contemporary classical new music post-classical improvisation",
    "mercure_des_arts": "classical contemporary music improvisation",
    "cinra": "culture music art improvisation",
    "artscape": "art sound art contemporary music improvisation",
    "varelser": "japanese experimental noise improvisation avant-garde",
    "ajazznoise": "free jazz japanese improvisation noise experimental",
    "kansai_studies": "kansai noise experimental live japanese",
    "prtcll": "experimental underground cassette indie label",
    "komekyo510": "experimental avant-garde noise reviews",
    "leap250": "japanese music indie alternative monthly roundup",
}


def load_sites(only: set[str] | None = None):
    """RSS 层的站点。only 非空时只取这些 site id（Camofox worker 做"RSS 优先检查"时用）。"""
    with open(SITES_JSON) as f:
        data = json.load(f)
    sites = [s for s in data["sites"] if s.get("has_rss") and s.get("rss_url")]
    return [s for s in sites if not only or s["id"] in only]


def _parse_feed(rss_url: str):
    """抓 feed，带一条降级路径。

    urllib 默认 opener 用 http.client._create_https_context() 建 TLS context，
    它会带 ALPN(http/1.1) + post_handshake_auth。Fastly 的 bot defense
    按 TLS ClientHello 指纹打分，命中就把响应换成 "Client Challenge"
    （HTTP 200 + text/html + 3KB 挑战页），feedparser 解析出 0 条 entry。

    实测 bandcamp_daily 稳定 0 条（6/6 次），换 ssl.create_default_context()
    （不带 ALPN/PHA）后同一 URL 稳定 38 条。

    只在「解析失败(bozo) + 0 条 entry」时重试——那是挑战页的特征。
    合法但没更新的 feed 是 bozo=False，不该多发一次请求（月更站常年 0 条）。
    注意别改 User-Agent——实测浏览器 UA 反而会让 avant_music_news 取不到。
    """
    feed = feedparser.parse(rss_url)
    if getattr(feed, "entries", None) or not getattr(feed, "bozo", False):
        return feed
    try:
        ctx = ssl.create_default_context()
        handlers = [urllib.request.HTTPSHandler(context=ctx)]
        retry = feedparser.parse(rss_url, handlers=handlers)
    except Exception:
        return feed
    return retry if getattr(retry, "entries", None) else feed


def _pick_from_archive(num=3):
    """fluid_radio 特殊路径：调用 pick_fluid_radio_archive.py 子进程随机抽 N 条。

    返回 [(site_id, items)] 格式与正常 RSS 抓取一致。
    """
    script_dir = Path(__file__).resolve().parent
    picker = script_dir / "pick_fluid_radio_archive.py"
    try:
        proc = subprocess.run(
            ["python3", str(picker), "-n", str(num)],
            capture_output=True, text=True, timeout=60,
        )
        if proc.returncode != 0:
            print(f"  [fluid_radio] pick 失败: {proc.stderr.strip()[:200]}", file=sys.stderr)
            return []
        data = json.loads(proc.stdout)
        return data.get("items", [])
    except Exception as e:
        print(f"  [fluid_radio] pick 异常: {e}", file=sys.stderr)
        return []


def parse_rss_date(entry):
    from time import mktime
    if hasattr(entry, "published_parsed") and entry.published_parsed:
        return datetime.fromtimestamp(mktime(entry.published_parsed)).date()
    if hasattr(entry, "updated_parsed") and entry.updated_parsed:
        return datetime.fromtimestamp(mktime(entry.updated_parsed)).date()
    return None


def get_body(entry):
    """feed 的 content:encoded / summary → 保留段落的纯文本（实体全部解码）。

    旧实现用 `re.sub(r"<[^>]+>", "", body)` 去标签再把空白压成一个空格：段落之间被粘成一个词
    （"…end.Start…"），&nbsp; / &#8217; 原样留在正文里。清洗统一走 rec_text.html_to_text。
    feed 页脚（"The post X first appeared on Y."）不在这里剥，接入层 rec_ingest 负责。
    """
    body = ""
    if hasattr(entry, "content") and entry.content:
        body = entry.content[0].value if entry.content[0].value else ""
    if not body and hasattr(entry, "summary"):
        body = entry.summary
    if not body and hasattr(entry, "description"):
        body = entry.description
    return html_to_text(body)


def parse_artist_album(title):
    """按 "艺人 — 专辑" 猜一次。只是给下游的线索：真正的艺人 / 专辑由 rec_llm 从正文里抽。
    很多站不是这个格式（"艺人 :: 专辑"、"Review: …"、整句标题），猜错是常态，不要当结论用。"""
    for sep in [" — ", " – ", " - "]:
        parts = title.split(sep, 1)
        if len(parts) == 2:
            return parts[0].strip(), parts[1].strip()
    return "", title


def scrape_site(site, cutoff_date):
    site_id = site["id"]
    name = site["name"]
    rss_url = site["rss_url"]

    # 特殊站点：fluid_radio 走 archive 随机抽取（根 feed 已被博彩污染）
    # 见 references/2026-08-15-fluid-radio-archive-pick.md
    if site_id == "fluid_radio":
        return site_id, _pick_from_archive(num=3)

    feed = _parse_feed(rss_url)
    entries = feed.entries if hasattr(feed, "entries") else []
    if not entries:
        print(f"  [{site_id}] 0 条", file=sys.stderr)
        return site_id, []

    tags = TAG_MAP.get(site_id, "")
    items = []
    for entry in entries:
        pub_date = parse_rss_date(entry)
        if pub_date is None or pub_date < cutoff_date:
            continue
        title = entry.get("title", "").strip()
        artist, album = parse_artist_album(title)
        body = get_body(entry)
        items.append({
            # 原始标题，一字不改。下游（rec_ingest / rec_llm）靠它判断文章类型、列资讯标题；
            # artist / album 只是按 "艺人 — 专辑" 猜的线索。旧版没有 title，猜错的拆分就成了唯一的"事实"。
            "title": title,
            "album": album,
            "artist": artist,
            "score": None,
            "url": entry.get("link", ""),
            "source": name,
            "pub_date": pub_date.isoformat(),
            "tags": tags,
            "excerpt": body[:500],
            "body": body,
            "site_id": site_id,
            "crawl_status": "success",
        })

    print(f"  [{site_id}] {len(items)} 条", file=sys.stderr)
    return site_id, items


def main():
    parser = argparse.ArgumentParser(description="RSS 并发抓取 → 统一 JSON")
    parser.add_argument("-o", "--output", help="输出 JSON 文件（缺省 stdout）")
    parser.add_argument("--days", type=float, default=DEFAULT_DAYS)
    parser.add_argument("--date", help="基准日期 YYYY-MM-DD（缺省今天）")
    parser.add_argument("--site", help="只抓这些 site id（逗号分隔）")
    parser.add_argument("--workers", type=int, default=8,
                        help="并发线程数（default 8，VPN 下不宜太高）")
    args = parser.parse_args()

    ref_date = (datetime.strptime(args.date, "%Y-%m-%d").date()
                if args.date else datetime.now(timezone.utc).date())
    cutoff_date = ref_date - timedelta(days=args.days)

    only = {s.strip() for s in args.site.split(",") if s.strip()} if args.site else None
    sites = load_sites(only)
    if only:
        missing = only - {s["id"] for s in sites}
        if missing:
            print(f"⚠ 这些 site id 不在 RSS 层（没有 has_rss + rss_url）: {', '.join(sorted(missing))}", file=sys.stderr)
    print(f"RSS: {len(sites)} 站, {args.workers} 线程, cutoff ≥ {cutoff_date}",
          file=sys.stderr)

    all_items = []
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(scrape_site, s, cutoff_date): s["id"]
                   for s in sites}
        for future in as_completed(futures):
            try:
                _site_id, items = future.result()
                all_items.extend(items)
            except Exception as e:
                print(f"  [{futures[future]}] 💥 {e}", file=sys.stderr)

    all_items.sort(key=lambda r: r["pub_date"], reverse=True)

    result = {
        "meta": {
            "total": len(all_items),
            "scraped_at": datetime.now(timezone.utc).isoformat(),
            "cutoff_date": cutoff_date.isoformat(),
        },
        "items": all_items,
    }

    output = json.dumps(result, indent=2, ensure_ascii=False)
    if args.output:
        Path(args.output).write_text(output, encoding="utf-8")
        print(f"\n✅ {len(all_items)} 条 → {args.output}", file=sys.stderr)
    else:
        print(output)


if __name__ == "__main__":
    main()
