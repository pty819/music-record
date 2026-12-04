#!/usr/bin/env python3
"""rec_llm — 一篇文章 → 它实际评述的 N 张发行（抽取 + 评分 + 中文简评），并做确定性校验。

这是 v2 推翻"一个 URL = 一张专辑"的地方。旧管线 process_reviews.py 的输出 schema 只有
{"total_score","genre","cn_summary"}：一篇评了 30 张唱片的年度榜单只能拿到一个分、一段总结，
模型即使看出"这是新闻汇总"也没有字段可以表达。正文还被 body[:3000] 硬截断。

v2 的一次调用：
    输入  一篇文章（或长文的一段）+ 站点标题惯例 + 抓取器线索（仅供参考）
    输出  {"kind", "article_summary", "releases": [{artist, album, label, performers, format,
                                                      role, evidence, genre, score, cn_summary}]}

防瞎编的三道闸（都是代码，不信任模型自述）：
1. evidence 必须是正文里逐字存在的句子（归一化后做子串匹配）；
2. evidence 找不到时，artist / album 至少一个要真的出现在标题或正文里；
3. 两者都不满足 → 丢弃并记入 dropped。role=mention（只被列名）的条目不打分、不进推荐。

长文按段落分块（rec_text.chunk_text），逐块抽取后按身份键合并——不再截断。

caller 可注入（测试用录制的真实响应），默认走 provider_failover.call_text_with_failover。
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import provider_failover
from rec_identity import ROLE_RANK, group_by_release, release_key
from rec_text import CHUNK_CHARS, chunk_text, norm_match

KINDS = ("album_review", "multi_review", "news", "interview", "feature", "live", "playlist", "non_music")
FORMATS = ("album", "ep", "single", "compilation", "live", "reissue", "box", "mixtape", "soundtrack", "other")
ROLES = ("primary", "secondary", "mention")
MIN_TEXT_FOR_LLM = 60   # 正文短于这个数（或只有标题）就不调 LLM：只能列进"资讯"
VA = {"various artists", "various", "va"}

RUBRIC = """该用户主要关注（按偏好排序）：实验/前卫、学院派爵士与自由即兴、电子（IDM/ambient/glitch）、
世界音乐、暗潮（darkwave/dark ambient/industrial/goth/EBM/post-punk）、当代古典/现代作曲。

1. 口味匹配度（权重最高）：上述类型 → 7–10；接近上述口味的跨界融合 → 5–7；
   主流流行 / 商业摇滚 / 非当代的纯古典 / 非世界的纯民谣 → 1–4。
2. 创新性：独特的艺术视角、创新的声音设计、实验性元素加分；模式化的类型作品减分。
3. 跨领域融合：融合多种类型（爵士+电子、世界+实验、暗潮+古典）加分。
4. 地区特色：来自非主流音乐地区（东南亚、东欧、非洲、拉丁美洲、中东）+1；
   有独特的文化视角或传统乐器融合再 +1。
5. 主流降权：大型主流厂牌（Universal/Sony/Warner）、纯商业发行 −1 到 −2。
6. 信息量修正：原文对这张发行的描述不足两句，或正文总共不到约 600 字符时，score 不得高于 6；
   描述少到无法判断 → 1–2。
7. 再版 / 周年 / 档案发行按作品本身的艺术价值评分，不因为是旧作而减分。"""

_INSTRUCTIONS = f"""## 第一步：判断文章类型 kind（单选）
- album_review   全文围绕一张发行
- multi_review   乐评合集 / 专栏 / 榜单 / 月度年度总结，评述多张发行
- news           新闻、发行预告、巡演与演出预告、音乐节、厂牌动态
- interview      访谈
- feature        专题、随笔、人物特写、分析文章
- live           现场演出评论
- playlist       歌单、电台节目、DJ mix
- non_music      与音乐发行无关：书籍、影视、设备、展览、博彩广告等

## 第二步：提取 releases
不论 kind 是什么，只要文章对某张**具体的发行**（专辑 / EP / 单曲 / 合辑 / 再版 / 现场录音 / 原声）
给出了实质描述，就为它输出一条：
- artist       艺人或乐队名。古典音乐填作曲家；若文章并没有突出某位作曲家（例如演奏家的合集专辑），
               填主要演奏者。演奏者、指挥写进 performers。
- album        发行名称，同样保留原文。单曲填曲名。
- performers   可选。古典 / 爵士的演奏者、指挥，用原文措辞；没有就填 null。
- label        可选。厂牌，原文措辞；没有就填 null。
- format       album | ep | single | compilation | live | reissue | box | mixtape | soundtrack | other
- role         primary（文章主体就是它，或合集中用整段评述它）
               | secondary（有两句以上实质描述）
               | mention（只被列名或一句话带过，没有评述）
- evidence     从正文**逐字复制** 1–2 句最能说明"这张发行是什么、做得怎样"的原文句子。
               必须能在正文里原样找到，不要改写、不要拼接不相邻的句子。
- genre        英文风格标签 3–6 个，用 " / " 分隔，按主要到次要排列
- score        1–10 整数，按下方评分细则
- cn_summary   150–300 字中文简评：这张发行做了什么、怎么做的、为什么值得或不值得听。
               **专有名词（艺人、专辑、厂牌、人名、曲名、地名）保留原文，不要音译成中文**；
               风格、乐器这类普通名词用中文（ambient → 氛围，saxophone → 萨克斯），不要中英夹杂。
               不要写"令人惊叹 / 必听"之类的套话，不要讨论评分规则。

硬性要求：
1. artist 与 album 用原文的写法：不翻译、不音译、不改变大小写风格、不补充原文没有的名字。
2. 只提取正文里真实出现、且有实质描述的发行。只出现在侧栏、"相关文章"、页脚、广告里的名字不算。
3. role=mention 的条目只在合集类文章（multi_review / playlist）里输出，且 evidence、genre、score、
   cn_summary 填 null。其他类型文章里被顺带提到的名字不输出。
4. news / interview / feature / live / playlist / non_music 文章，如果没有任何一张发行得到两句以上的
   实质描述，releases 输出空数组。
5. 原文只给了艺人没给专辑名时不要凭印象补专辑名；给不出 album 的条目不输出。

## 第三步：文章概要
article_summary  用 1–2 句中文（60 字以内）概括这篇文章讲了什么。releases 为空时必填，
用于报告的"资讯"栏目。专有名词保留原文。

## 评分细则（score，1–10 整数）
{RUBRIC}

## 输出格式
只输出一个 JSON 对象，不要 markdown 代码块，不要任何解释：
{{"kind": "...",
 "article_summary": "...",
 "releases": [{{"artist": "...", "album": "...", "performers": null, "label": null, "format": "album",
                "role": "primary", "evidence": "...", "genre": "...", "score": 8, "cn_summary": "..."}}]}}"""


def build_prompt(article: dict, chunk: str, part: int = 1, parts: int = 1, seen: list[str] | None = None) -> str:
    """seen：长文前面几段已提取到的"艺人 — 专辑"，让后面几段沿用同一写法（否则同一张碟并不起来）。"""
    hints = []
    if article.get("hint_note"):
        hints.append(str(article["hint_note"]))
    if article.get("hint_artist") or article.get("hint_album"):
        hints.append(f"线索（来自抓取器，可能有错，仅供参考）："
                     f"艺人=「{article.get('hint_artist') or ''}」 专辑=「{article.get('hint_album') or ''}」")
    head = [
        "你是音乐编辑。下面是一篇从音乐媒体抓来的文章。请判断文章类型，"
        "提取其中**每一张被实际评述的音乐发行**，并逐张评分、写中文简评。",
        "", "## 文章",
        f"站点: {article.get('source') or ''}（{article.get('site_id') or ''}）",
        f"标题: {article.get('title') or '（无）'}",
        f"链接: {article.get('url') or ''}",
        f"发布日期: {article.get('pub_date') or ''}",
    ]
    if article.get("archive_pick"):
        head.append("说明: 这条来自该站的历史存档（不是近期的发行），按作品本身评分。")
    head += hints
    if parts > 1:
        note = (f"说明: 这是长文章的第 {part}/{parts} 段。只提取**这一段里**被评述的发行；"
                "kind 按这一段的内容判断（本段评述了多张就填 multi_review）。")
        if part > 1 and seen:
            note += (f"前面几段已经提取到：{'；'.join(seen)}。"
                     "如果这一段讲的是其中同一张，artist 和 album 必须沿用这里的写法。")
        note += "article_summary 仍然必填。" if part == 1 else "article_summary 填空字符串。"
        head.append(note)
    head += ["", "## 正文", chunk.strip(), "", _INSTRUCTIONS]
    return "\n".join(head)


# ── 响应解析 ───────────────────────────────────────────────


def _shape(obj) -> dict | None:
    if not isinstance(obj, dict):
        return None
    rel = obj.get("releases")
    if isinstance(rel, dict):
        rel = [rel]
    if not isinstance(rel, list):
        rel = []
    return {
        "kind": str(obj.get("kind") or "").strip().lower(),
        "article_summary": str(obj.get("article_summary") or "").strip(),
        "releases": [r for r in rel if isinstance(r, dict)],
    }


def _loads(s: str):
    try:
        return json.loads(s)
    except (json.JSONDecodeError, ValueError):
        return None


def _salvage(text: str) -> dict | None:
    """输出被截断（max_tokens 用尽）时，把已经完整的部分捞回来。"""
    kind = re.search(r'"kind"\s*:\s*"([a-z_]+)"', text)
    summ = re.search(r'"article_summary"\s*:\s*"((?:[^"\\]|\\.)*)"', text)
    releases: list[dict] = []
    start = text.find('"releases"')
    if start != -1:
        i = text.find("[", start)
        depth = 0
        obj_start = None
        in_str = False
        esc = False
        for j in range(i, len(text)) if i != -1 else []:
            c = text[j]
            if in_str:
                if esc:
                    esc = False
                elif c == "\\":
                    esc = True
                elif c == '"':
                    in_str = False
                continue
            if c == '"':
                in_str = True
            elif c == "{":
                if depth == 0:
                    obj_start = j
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0 and obj_start is not None:
                    r = _loads(text[obj_start: j + 1])
                    if isinstance(r, dict):
                        releases.append(r)
                    obj_start = None
            elif c == "]" and depth == 0:
                break
    if not kind and not releases:
        return None
    return {"kind": kind.group(1) if kind else "", "article_summary": summ.group(1) if summ else "",
            "releases": releases}


def parse_response(text: str) -> dict | None:
    """从模型输出里取出生成对象：直接解析 → 代码块 → 最外层花括号 → 截断残片打捞。"""
    if not text:
        return None
    t = text.strip()
    obj = _loads(t)
    if obj is None:
        m = re.search(r"```(?:json)?\s*\n(.*?)\n?\s*```", t, re.DOTALL)
        obj = _loads(m.group(1).strip()) if m else None
    if obj is None:
        a, b = t.find("{"), t.rfind("}")
        if a != -1 and b > a:
            obj = _loads(t[a: b + 1])
    shaped = _shape(obj)
    if shaped is not None:
        return shaped
    return _salvage(t)


# ── 校验 ───────────────────────────────────────────────────


def _s(v) -> str:
    return " ".join(str(v or "").split())


def _score(v) -> int | None:
    if isinstance(v, bool) or v is None:
        return None
    try:
        n = int(float(str(v).strip()))
    except (TypeError, ValueError):
        return None
    return max(1, min(10, n))


def _names_found(artist: str, album: str, text_norm: str) -> bool:
    cands = [norm_match(artist), norm_match(album)]
    for x in (artist, album):
        cands.append(norm_match(re.sub(r"^(?:the|a|an)\s+", "", x, flags=re.I)))
    cands.append(norm_match(re.sub(r"\([^()]*\)", "", album)))      # 去掉括号里的厂牌 / 版本
    cands += [norm_match(f"{artist} {album}"), norm_match(f"{album} {artist}")]
    if norm_match(artist) in VA:
        cands.append(norm_match(album))
    return any(len(c) >= 2 and c in text_norm for c in cands)


def evidence_found(evidence: str, text_norm: str) -> bool:
    """证据是否真的在正文里。模型常用 … 拼接不相邻的句子，所以逐句核对。"""
    e = norm_match(evidence)
    if len(e) < 12:
        return False
    if e in text_norm:
        return True
    for sent in re.split(r"(?<=[.!?。！？])\s+|…+|\s*\.\.\.\s*", evidence):
        n = norm_match(sent)
        if len(n) >= 25 and n in text_norm:
            return True
    return len(e) >= 40 and e[:40] in text_norm


def validate_release(raw: dict, text_norm: str) -> tuple[dict | None, str]:
    """一条模型输出 → 校验后的发行，或丢弃。返回 (release | None, reason)。"""
    artist = _s(raw.get("artist"))
    album = _s(raw.get("album"))
    if not artist and not album:
        return None, "no_identity"
    if len(artist) > 200 or len(album) > 240:
        return None, "bad_identity"
    role = _s(raw.get("role")).lower() or "primary"
    if role not in ROLES:
        role = "primary"
    names_ok = _names_found(artist, album, text_norm)
    evidence = _s(raw.get("evidence"))
    ev_ok = evidence_found(evidence, text_norm)
    if not names_ok and not ev_ok:
        return None, "unverified"
    fmt = _s(raw.get("format")).lower()
    rel = {
        "key": release_key(artist, album),
        "artist": artist,
        "album": album or artist,
        "performers": _s(raw.get("performers")) or None,
        "label": _s(raw.get("label")) or None,
        "format": fmt if fmt in FORMATS else "other",
        "role": role,
        "evidence": evidence,
        "genre": _s(raw.get("genre")) or "",
        "score": _score(raw.get("score")),
        "cn_summary": _s(raw.get("cn_summary")),
        "verified": "evidence" if ev_ok else "names",
    }
    reason = "ok"
    if role != "mention" and (not rel["cn_summary"] or rel["score"] is None):
        # 有实质内容但没给出可用的分 / 简评：降级为提及，不丢
        rel["role"], reason = "mention", "degraded:mention"
    if role == "mention":
        rel["score"], rel["cn_summary"] = None, ""
    return rel, reason


# ── 文章级流程 ─────────────────────────────────────────────


def _rank(r: dict) -> tuple:
    return (ROLE_RANK.get(r.get("role"), 9), r.get("verified") != "evidence", -len(r.get("cn_summary") or ""))


def _coalesce(rs: list[dict]) -> dict:
    """同一张发行的多条抽取（长文的不同段）并成一条。

    角色取最高的，简评取最长的；分数取各段平均——每一段只看到半篇正文，给分会不一样
    （the_classic_review 真实条目：前段 7、后段 4）；演奏者 / 厂牌 / 风格取先给出的。
    """
    base = dict(min(rs, key=_rank))
    scores = [x["score"] for x in rs if x.get("score") is not None and x.get("role") != "mention"]
    if len(set(scores)) > 1:
        base["score"] = int(sum(scores) / len(scores) + 0.5)
    for f in ("performers", "label", "genre", "evidence"):
        if not base.get(f):
            base[f] = next((x.get(f) for x in rs if x.get(f)), base.get(f))
    base["aka"] = sorted({x["album"] for x in rs if x.get("album") and x["album"] != base.get("album")})
    return base


def merge_parts(parts: list[dict]) -> dict:
    """把长文各段的结果并成一份：kind 取先给出的有效值，article_summary 取第一个非空的，
    releases 先按身份键去重（同一段里重复出现的）。跨段的同一张碟在 extract_article 里
    校验之后再用 group_by_release 归并。"""
    kind = next((p["kind"] for p in parts if p.get("kind") in KINDS), "")
    summary = next((p["article_summary"] for p in parts if p.get("article_summary")), "")
    best: dict[str, dict] = {}
    for p in parts:
        for r in p.get("releases") or []:
            k = release_key(_s(r.get("artist")), _s(r.get("album")))   # 模型输出里没有 key，按身份算
            if not k:
                continue
            best.setdefault(k, r)
    rels = list(best.values())
    if len(rels) > 1 and kind in ("", "album_review"):
        kind = "multi_review"
    return {"kind": kind, "article_summary": summary, "releases": rels}


def _default_caller(prompt: str):
    return provider_failover.call_text_with_failover(prompt)


def extract_article(article: dict, caller=None) -> dict:
    """一篇文章 → 抽取结果。不抛异常；失败用 error 字段表达。

    返回 {kind, article_summary, releases, mentions, dropped, calls, provider, error, partial, errors}
      error == "all-failed"  → 一次都没成功，调用方可重试
      partial                → 长文的部分段失败，或输出到预算上限仍被截断：结果不完整但可用
      errors                 → 每次失败 / 截断的人话原因（进 processed.json 和报告脚注，不静默降级）

    caller(prompt) 返回 (text|None, provider) 或 (text|None, provider, note)；note=="truncated" 表示
    text 是被截断的残缺输出。默认 caller 是 provider_failover.call_text_with_failover。
    """
    caller = caller or _default_caller
    out = {"kind": "", "article_summary": "", "releases": [], "mentions": [], "dropped": [],
           "calls": 0, "provider": "", "error": None, "partial": False, "errors": []}
    if article.get("prefilter"):
        out["kind"] = "spam"
        return out
    text = article.get("text") or ""
    if article.get("text_chars", len(text)) < MIN_TEXT_FOR_LLM:
        out["kind"] = "title_only"
        return out

    chunks = chunk_text(text)
    text_norm = norm_match((article.get("title") or "") + "\n" + text)
    kinds: list[str] = []
    summaries: list[str] = []
    validated: list[dict] = []        # 每一条都先单独校验，再跨段归并
    providers: list[str] = []
    failed_parts = 0

    def take(parsed: dict) -> None:
        if parsed.get("kind") in KINDS and parsed["kind"] not in kinds:
            kinds.append(parsed["kind"])
        if parsed.get("article_summary"):
            summaries.append(parsed["article_summary"])
        for r in parsed.get("releases") or []:
            rel, reason = validate_release(r, text_norm)
            if rel is None:
                out["dropped"].append({"artist": _s(r.get("artist")), "album": _s(r.get("album")), "reason": reason})
                continue
            validated.append(rel)

    for i, ch in enumerate(chunks, 1):
        seen = [f"{v['artist']} — {v['album']}" for v in validated if v["role"] != "mention"]
        res = caller(build_prompt(article, ch, i, len(chunks), seen))
        raw, provider, note = (tuple(res) + ("", ""))[:3]      # 2 元组 / 3 元组都接受
        out["calls"] += 1
        if raw is None:
            failed_parts += 1
            out["errors"].append(f"第{i}段 {provider}: {note}" if note else f"第{i}段 {provider}")
            continue
        if note == "truncated":
            out["errors"].append(f"第{i}段输出到预算上限仍被截断，只取回已完整的部分")
        parsed = parse_response(raw)
        if parsed is None:
            failed_parts += 1
            out["errors"].append(f"第{i}段 {provider}: 输出无法解析为 JSON")
            continue
        take(parsed)
        if provider and provider not in providers:
            providers.append(provider)
    if not kinds and not validated and not summaries:
        out["error"] = "all-failed"
        return out
    out["partial"] = failed_parts > 0 or any("截断" in e for e in out["errors"])
    out["provider"] = ",".join(providers)
    # kind 取先给出的有效值；模型没给但抽到了发行 → 按张数定；多段各评了一张不同的 → 整篇算合集
    kind = next((k for k in kinds if k != "album_review"), kinds[0] if kinds else "")
    if not kind:
        kind = "album_review" if validated else "feature"
    if len(group_by_release(validated)) > 1 and kind == "album_review":
        kind = "multi_review"
    out["kind"] = kind
    out["article_summary"] = summaries[0] if summaries else ""
    mentions_ok = kind in ("multi_review", "playlist")
    for group in group_by_release(validated):
        rel = group[0] if len(group) == 1 else _coalesce(group)
        if rel["role"] == "mention":
            if mentions_ok:
                out["mentions"].append(rel)
            else:
                out["dropped"].append({"artist": rel["artist"], "album": rel["album"], "reason": "mention"})
            continue
        out["releases"].append(rel)
    if not out["releases"] and not out["mentions"] and kind in ("album_review", "multi_review"):
        # 模型把文章判成乐评，却没给出（或没留下）任何一张发行——输出自相矛盾，不是"这篇文章没东西"。
        # 2026-12-04 真实运行（GLM-5.3-Flash）：boomkat 的两篇单曲评述就这样一声不响地没了，
        # 既不进推荐也不进资讯。改成 feature 让概要进"资讯与专题"，并在 dropped 里留痕。
        out["kind"] = "feature"
        if not out["dropped"]:
            out["dropped"].append({"artist": "", "album": "", "reason": "no_release"})
    return out


# ── 调试 / 录制 CLI ─────────────────────────────────────────


def _load_targets(args):
    if args.fixtures:
        p = Path(args.fixtures) if args.fixtures != "-" else Path(__file__).resolve().parent.parent / "tests/fixtures/articles.jsonl"
        rows = [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]
        if args.ids:
            want = set(args.ids.split(","))
            rows = [r for r in rows if r.get("_fixture_id") in want]
        return [("fixture:" + r.get("_fixture_id", "?"), r) for r in rows]
    from rec_ingest import build_articles
    doc = build_articles(Path(args.date_dir))
    rows = doc["articles"]
    if args.site:
        rows = [r for r in rows if r.get("site_id") == args.site]
    if args.url:
        rows = [r for r in rows if args.url in (r.get("url") or "")]
    return [("article", r) for r in rows]


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="单篇文章的抽取调试 / 响应录制（会真调 LLM）")
    ap.add_argument("--date-dir", help="日期目录，如 2026/12/2026-12-04")
    ap.add_argument("--fixtures", nargs="?", const="-", help="对 tests/fixtures/articles.jsonl 里的小样本跑")
    ap.add_argument("--ids", help="只跑这些 fixture_id（逗号分隔）")
    ap.add_argument("--site", help="只跑某个 site_id")
    ap.add_argument("--url", help="只跑 URL 含该子串的文章")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--record", help="把模型的原始响应按文章存进这个目录（测试回放用）")
    ap.add_argument("--replay", help="不调 LLM，用 --record 存下的响应回放")
    ap.add_argument("--json", action="store_true", help="输出完整 JSON")
    args = ap.parse_args(argv)
    if not args.date_dir and not args.fixtures:
        ap.error("需要 --date-dir 或 --fixtures")
    targets = _load_targets(args)
    if args.limit:
        targets = targets[: args.limit]

    def caller(prompt: str):
        return provider_failover.call_text_with_failover(prompt)

    def replayed_factory(rec: dict):
        it = iter(rec.get("chunks") or [])

        def call(prompt: str):
            item = next(it, None)
            return ((item or {}).get("raw"), "replay")   # 录制里失败的那一段是 null
        return call

    for label, article in targets:
        fid = label.split(":", 1)[1] if label.startswith("fixture:") else ""
        if article.get("_fixture_id"):                       # fixture 行是旧抓取器的原始条目
            from rec_ingest import to_article
            article = to_article(article)
        rec = None
        c = caller
        if args.replay:
            rec = json.loads((Path(args.replay) / _rec_name(article["url"])).read_text(encoding="utf-8"))
            c = replayed_factory(rec)
        usage_before = provider_failover.get_usage()
        if args.record and not args.replay:
            chunks = chunk_text(article.get("text") or "")
            raws: list[str | None] = []

            def recording(prompt: str, _raws=raws) -> tuple[str | None, str, str]:
                text, provider, note = provider_failover.call_text_with_failover(prompt)
                _raws.append(text)
                return text, provider, note
            c = recording
        res = extract_article(article, c)
        if args.record and not args.replay:
            after = provider_failover.get_usage()
            usage = {k: after[k] - usage_before[k] for k in after}
            out_dir = Path(args.record)
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / _rec_name(article["url"])).write_text(json.dumps(
                {"url": article["url"], "fixture_id": fid,
                 "title": article["title"], "site_id": article["site_id"], "usage": usage,
                 "chunks": [{"raw": r} for r in raws]}, ensure_ascii=False, indent=1), encoding="utf-8")
            print(f"    用量: 输入 {usage['input_tokens']} / 输出 {usage['output_tokens']}"
                  f"（思考 {usage['thinking_tokens']}）token，{usage['seconds']:.0f}s")
        if args.json:
            print(json.dumps({"article": {k: article[k] for k in ("url", "title", "site_id", "text_chars")},
                              "result": res}, ensure_ascii=False, indent=1))
            continue
        print(f"\n## [{article['site_id']}] {article['title'][:80]!r}  kind={res['kind']} "
              f"calls={res['calls']} err={res['error']} partial={res['partial']} via={res['provider']}")
        if res["article_summary"]:
            print(f"   概要: {res['article_summary'][:110]}")
        for r in res["releases"]:
            label = f" ({r['label']})" if r["label"] else ""
            print(f"   {str(r['score']):>2}/10 {r['role'][:4]} [{r['verified'][:4]}] {r['artist']} — {r['album']}{label}")
        for r in res["mentions"]:
            print(f"    ·  提及 {r['artist']} — {r['album']}")
        for d in res["dropped"]:
            print(f"    ✗  丢弃 [{d['reason']}] {d['artist']} — {d['album']}")
        for e in res["errors"]:
            print(f"    !  {e[:200]}")
    return 0


def _rec_name(url: str) -> str:
    import hashlib
    return hashlib.sha1(url.encode("utf-8")).hexdigest()[:16] + ".json"


if __name__ == "__main__":
    raise SystemExit(main())
