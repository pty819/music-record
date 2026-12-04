#!/usr/bin/env python3
"""rec_render — 把一天的抽取结果并成"当天视图"，渲染成日报 markdown 和结构化旁车。

旧管线 generate_report.py 做的事只有一件：把 processed.json 的条目按分排序、一个条目
一个 ### 标题。条目的 album / artist 是抓取器用正则从标题里猜的，所以报告里才会同时出现
"专辑 — 艺人"、"艺人 :: 专辑"、整篇文章标题当专辑名——因为模型根本没有"专辑"这个概念可以输出。

v2 在这里做四件事（纯函数，不调 LLM）：
  1. 同日合并：同一张碟被多个站点评过 → 一条（整篇乐评优先，其余进"另评"）
  2. 跨日抑制：之前推过的发行不再进主列表（规则见 _allowed_again），改列进"此前已推荐过"
  3. 分档排序：9-10 / 7-8 / 5-6 / 3-4
  4. 没有评任何一张碟的文章（新闻 / 访谈 / 专题 / 现场 / 歌单）进"资讯与专题"，
     合集里只是被列名的进"合集提及"——旧管线把它们要么当专辑、要么直接丢掉

标题行保持 `### {专辑} — {艺人}`，`**风格**` / `**评分**: N/10` / `**来源**: [..](..)` 三行
的格式不变，build_archive_db.py 这类按行解析的工具继续可用。

旁车 JSON（recommend/YYYY/MM/YYYY-MM-DD.json）是当天的结构化成品：身份键、角色、分数、来源。
它不进报告正文，但台账（rec_ledger）靠它跨日去重——markdown 标题行不足以表达身份。

命令行：python3 bin/rec_render.py --date-dir 2026/12/2026-12-04 [--write]
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from rec_identity import ROLE_RANK, within_day_merge

TZ = ZoneInfo("Asia/Shanghai")
MIN_SCORE = 3            # 用户要求砍掉 <=2 分
REPEAT_MIN_SCORE = 8     # 之前推过的碟，当时 <=4 分、这次 >=8 分才允许再进主列表
REPEAT_LOW_SCORE = 4
MAX_ARTICLES = 30        # 资讯栏目最多列这么多条，免得新闻站刷屏
NEWS_KINDS = ("news", "interview", "feature", "live", "playlist")
KIND_CN = {
    "album_review": "专辑乐评", "multi_review": "乐评合集", "news": "新闻", "interview": "访谈",
    "feature": "专题", "live": "现场", "playlist": "歌单", "non_music": "非音乐",
    "title_only": "仅标题", "spam": "广告",
}
TIERS = (
    ("🌟 杰出 (9-10)", 9, 11),
    ("⭐ 优秀 (7-8)", 7, 9),
    ("👍 不错 (5-6)", 5, 7),
    ("🔹 一般 (3-4)", 3, 5),
)


# ── 当天视图 ───────────────────────────────────────────────


def _allowed_again(prior, release: dict) -> bool:
    """之前推过的发行，什么情况下允许再进主列表。"""
    if prior.last_role == "mention":          # 上次只是在合集里被列名，这次有了实质评述
        return True
    then = prior.last_score if prior.last_score is not None else prior.best_score
    return then is not None and then <= REPEAT_LOW_SCORE and (release.get("score") or 0) >= REPEAT_MIN_SCORE


def _sort_key(r: dict) -> tuple:
    return (-(r.get("score") or 0), ROLE_RANK.get(r.get("role"), 9), r.get("source") or "")


def assemble_day(proc: dict, ledger=None, min_score: int = MIN_SCORE) -> dict:
    """processed.json（v2）→ 当天视图。ledger 可为 None（只做同日合并，不做跨日抑制）。"""
    articles = proc.get("articles") or {}
    pool = [r for rec in articles.values() for r in (rec.get("releases") or [])]
    kept, merged = within_day_merge(pool)
    recommended: list[dict] = []
    repeats: list[dict] = []
    low: list[dict] = []
    for r in kept:
        prior = ledger.prior(r["artist"], r["album"]) if ledger is not None else None
        if (r.get("score") or 0) < min_score:
            low.append(r)
        elif prior is not None and not _allowed_again(prior, r):
            r["prior"] = {
                "first_date": prior.first_date, "date": prior.last_date, "score": prior.last_score,
                "role": prior.last_role, "source": prior.sources[-1] if prior.sources else None,
                "url": prior.urls[-1] if prior.urls else None, "legacy": prior.legacy,
            }
            repeats.append(r)
        else:
            if prior is not None:
                r["again"] = "mention" if prior.last_role == "mention" else "score"
            recommended.append(r)
    recommended.sort(key=_sort_key)
    repeats.sort(key=_sort_key)

    news = [
        {"url": rec.get("url"), "title": rec.get("title") or "", "source": rec.get("source") or "",
         "site_id": rec.get("site_id") or "", "pub_date": rec.get("pub_date") or "",
         "kind": rec.get("kind") or "", "summary": rec.get("article_summary") or ""}
        for rec in articles.values()
        if rec.get("kind") in NEWS_KINDS and rec.get("article_summary")
    ]
    news.sort(key=lambda a: (a["pub_date"], a["title"]), reverse=True)

    mention_groups = [
        {"url": rec.get("url"), "title": rec.get("title") or "", "source": rec.get("source") or "",
         "kind": rec.get("kind") or "", "summary": rec.get("article_summary") or "",
         "items": [{"key": m.get("key"), "artist": m["artist"], "album": m["album"], "label": m.get("label")}
                   for m in rec.get("mentions") or []]}
        for rec in articles.values() if rec.get("mentions")
    ]
    mention_groups.sort(key=lambda g: (g["source"] or "", g["title"] or ""))

    kinds: dict[str, int] = {}
    for rec in articles.values():
        k = rec.get("kind") or ""
        kinds[k] = kinds.get(k, 0) + 1
    failed = sum(1 for rec in articles.values() if rec.get("error"))
    partial = sum(1 for rec in articles.values() if rec.get("partial"))
    meta = proc.get("meta") or {}
    return {
        "date": meta.get("date") or "",
        "releases": recommended,
        "repeats": repeats,
        "low": low,
        "articles": news,
        "mention_groups": mention_groups,
        "meta": meta,
        "stats": {
            "articles": len(articles),
            "history_dropped": int(meta.get("history_dropped") or 0),
            "releases": len(kept),
            "merged": merged,
            "recommended": len(recommended),
            "repeats": len(repeats),
            "low": len(low),
            "mentions": sum(len(g["items"]) for g in mention_groups),
            "news": len(news),
            "failed": failed,
            "partial": partial,
            "kinds": kinds,
        },
    }


# ── markdown ───────────────────────────────────────────────


def _link(text: str, url: str | None) -> str:
    text = str(text or "").replace("[", "［").replace("]", "］").replace("\n", " ").strip() or "（无题）"
    if not url:
        return text
    url = str(url).strip()
    if re.search(r"\s|[()]", url):
        return f"[{text}](<{url}>)"
    return f"[{text}]({url})"


def _stars(score: int) -> str:
    return "⭐" * max(1, score // 2) + ("½" if score % 2 else "")


def _heading(r: dict) -> str:
    album, artist = r.get("album") or "未知专辑", r.get("artist") or ""
    album = str(album).replace("\n", " ").strip(" #")
    artist = str(artist).replace("\n", " ").strip(" #")
    return f"### {album} — {artist}" if artist else f"### {album}"


def _release_block(r: dict) -> list[str]:
    score = r.get("score") or 0
    lines = [_heading(r)]
    if r.get("genre"):
        lines.append(f"**风格**: {r['genre']}")
    lines.append(f"**评分**: {score}/10  {_stars(score)}")
    lines.append(f"**来源**: {_link(r.get('source') or '未知来源', r.get('url'))}")
    if r.get("performers"):
        lines.append(f"**演奏**: {r['performers']}")
    if r.get("label"):
        lines.append(f"**厂牌**: {r['label']}")
    if r.get("tags"):
        lines.append(f"**标签**: {r['tags']}")
    if r.get("from_kind") and r["from_kind"] != "album_review" and r.get("from_title"):
        lines.append(f"**出处**: {_link(r['from_title'], r.get('url'))}（{KIND_CN.get(r['from_kind'], r['from_kind'])}）")
    if r.get("archive_pick"):
        lines.append("**存档**: 来自该站的历史存档，不是近期发行")
    if r.get("again"):
        lines.append("**再评**: " + ("此前只在合集里被列名，这次有了实质评述" if r["again"] == "mention"
                                    else "此前评分不高，这次评价明显不同"))
    if r.get("also_sources"):
        parts = [f"{_link(o.get('source') or '另评', o.get('url'))}（{o['score']}/10）" if o.get("score") is not None
                 else _link(o.get("source") or "另评", o.get("url")) for o in r["also_sources"]]
        lines.append("**另评**: " + "；".join(parts))
    if r.get("cn_summary"):
        lines.append(f"> {r['cn_summary']}")
    if r.get("evidence"):
        lines.append(f"> \n> 原文：*{r['evidence']}*")
    lines.append("")
    return lines


def render_markdown(day: dict, now: datetime | None = None) -> str:
    s = day["stats"]
    now = now or datetime.now(TZ)
    lines = [f"# 🎵 每日音乐推荐 — {day['date']}", ""]
    if not s["articles"]:
        lines += ["共整理 0 篇文章，筛选 0 条推荐。", ""]
    else:
        kinds = s["kinds"]
        reviews = kinds.get("album_review", 0) + kinds.get("multi_review", 0)
        lines.append(
            f"共整理 {s['articles']} 篇文章（乐评 {reviews} 篇，另有新闻 / 访谈 / 专题 {s['news']} 篇），"
            f"从中提取出 {s['releases']} 张被实际评述的发行，筛选 {s['recommended']} 条推荐。")
        extra = []
        if s["merged"]:
            extra.append(f"{s['merged']} 张被多个站点评述，已合并")
        if s["repeats"]:
            extra.append(f"{s['repeats']} 张此前推过（见文末）")
        if extra:
            lines.append("（" + "；".join(extra) + "）")
        lines.append(f"评分范围 {MIN_SCORE}-10 分。")
        lines.append("")

    for name, lo, hi in TIERS:
        items = [r for r in day["releases"] if lo <= (r.get("score") or 0) < hi]
        if not items:
            continue
        lines += ["---", f"## {name}", ""]
        for r in items:
            lines += _release_block(r)

    if day["articles"]:
        shown = day["articles"][:MAX_ARTICLES]
        lines += ["---", "## 📰 资讯与专题", "", "以下文章没有评述某一张唱片（新闻、访谈、专题、现场、歌单）。", ""]
        for a in shown:
            kind = KIND_CN.get(a["kind"], a["kind"])
            where = " · ".join(x for x in (a["source"], kind) if x)
            head = _link(a["title"], a["url"])
            lines.append(f"- **{head}**（{where}）" + (f" — {a['summary']}" if a["summary"] else ""))
        if len(day["articles"]) > len(shown):
            lines.append(f"- …另有 {len(day['articles']) - len(shown)} 篇未列")
        lines.append("")

    if day["mention_groups"]:
        lines += ["---", "## 🗒 合集提及", "",
                  "只在合集中被列名、没有实质评述的发行，不评分。", ""]
        for g in day["mention_groups"]:
            names = "；".join(f"{m['artist']} — {m['album']}" if m["artist"] else m["album"] for m in g["items"])
            lines.append(f"- {_link(g['title'] or g['source'], g['url'])}：{names}")
        lines.append("")

    if day["repeats"]:
        lines += ["---", "## 🔁 此前已推荐过", "",
                  "同一张发行今天又有新的评述。已进过主列表，这里只列一笔。", ""]
        for r in day["repeats"]:
            p = r["prior"]
            when = p.get("date") or ""
            was = f"{p['score']}/10" if p.get("score") is not None else ("仅合集提及" if p.get("role") == "mention" else "未评分")
            lines.append(
                f"- {_heading(r)[4:]} — 今天 {_link(r.get('source') or '', r.get('url'))}"
                f"评 {r.get('score')}/10；首次推荐 {p.get('first_date') or when}"
                + (f"（{was}）" if was else ""))
        lines.append("")

    lines.append("---")
    lines.append(f"*生成时间：{now.strftime('%Y-%m-%d %H:%M')}（北京时间）*")
    flow = f"*数据来源：{s['articles']} 篇文章 → {s['releases']} 张发行 → 推荐 {s['recommended']} 条"
    if s["mentions"]:
        flow += f"，合集提及 {s['mentions']} 条"
    if s["history_dropped"]:
        flow += f"；另有 {s['history_dropped']} 篇是此前已处理过的文章，未重复处理"
    lines.append(flow + "*")
    llm = (day.get("meta") or {}).get("llm") or {}
    if llm.get("calls"):
        mins = llm.get("seconds", 0) / 60
        lines.append(
            f"*LLM：{llm.get('provider') or '—'}，{llm['calls']} 次调用，输入 {llm.get('input_tokens', 0)} / "
            f"输出 {llm.get('output_tokens', 0)} token（其中思考 {llm.get('thinking_tokens', 0)}），"
            f"用时 {mins:.0f} 分*")
    warns = []
    if s["failed"]:
        warns.append(f"{s['failed']} 篇抽取失败，下次运行自动重试")
    if s["partial"]:
        warns.append(f"{s['partial']} 篇结果不完整（长文部分段落失败或输出被截断）")
    if warns:
        lines.append("*⚠ 未完成：" + "；".join(warns) + "。当天的推荐可能偏少。*")
    return "\n".join(lines) + "\n"


# ── 旁车 JSON ──────────────────────────────────────────────


def _slim(r: dict) -> dict:
    keys = ("key", "artist", "album", "score", "role", "source", "url", "from_kind", "archive_pick",
            "also_sources", "verified", "tags")
    return {k: r[k] for k in keys if r.get(k) not in (None, False, [], "")}


def sidecar(day: dict) -> dict:
    """当天的结构化成品。低分与重复的发行也写进来——明天它们也在台账里。"""
    return {
        "schema": 2,
        "date": day["date"],
        "releases": [_slim(r) for r in day["releases"] + day["repeats"] + day["low"]],
        "mentions": [
            {"key": m.get("key"), "artist": m["artist"], "album": m["album"], "source": g["source"], "url": g["url"]}
            for g in day["mention_groups"] for m in g["items"] if m.get("key")
        ],
        "articles": [{"url": a["url"], "title": a["title"], "source": a["source"], "site_id": a["site_id"],
                      "kind": a["kind"]} for a in day["articles"]],
        "meta": {
            "counts": {k: v for k, v in day["stats"].items() if k != "kinds"},
            "kinds": day["stats"]["kinds"],
            "llm": (day.get("meta") or {}).get("llm") or {},
            "generated_at": datetime.now(TZ).isoformat(timespec="seconds"),
        },
    }


def write_outputs(day: dict, report: Path, side: Path) -> None:
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(render_markdown(day), encoding="utf-8")
    side.write_text(json.dumps(sidecar(day), ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    import argparse
    import sys
    from datetime import date as _date

    ap = argparse.ArgumentParser(description="把 processed.json（v2）渲染成日报（不调 LLM）")
    ap.add_argument("--date-dir", required=True, help="日期目录，如 2026/12/2026-12-04")
    ap.add_argument("--root", default=None, help="仓库根目录（算跨日台账用；默认按脚本位置推断）")
    ap.add_argument("--write", action="store_true", help="写 recommend/ 下的 md 与 json；默认只把 markdown 打印到 stdout")
    args = ap.parse_args(argv)
    proc = json.loads((Path(args.date_dir) / "processed.json").read_text(encoding="utf-8"))
    if (proc.get("meta") or {}).get("schema") != 2:
        print("processed.json 不是 v2（schema != 2）", file=sys.stderr)
        return 2
    if not args.write:
        print(render_markdown(assemble_day(proc)), end="")
        return 0

    import rec_ledger

    root = Path(args.root) if args.root else Path(__file__).resolve().parent.parent
    d = _date.fromisoformat(proc["meta"]["date"])
    day = assemble_day(proc, rec_ledger.build_ledger(root, d, log=lambda m: print(m, file=sys.stderr)))
    sub = root / "recommend" / d.strftime("%Y") / d.strftime("%m")
    write_outputs(day, sub / f"{d.isoformat()}.md", sub / f"{d.isoformat()}.json")
    print(f"✅ {day['stats']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
