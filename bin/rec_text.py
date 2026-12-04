#!/usr/bin/env python3
"""rec_text — 文本清洗：HTML → 保留段落的纯文本、实体解码、feed 页脚剥离、分块。

v2 管线里所有送进 LLM 的正文都先过这里。旧管线的 fast-rss-scrape.get_body()
用 `re.sub(r"<[^>]+>", "", body)` 去标签：段落之间被粘成一个词
（"…end.Start…"），&nbsp; / &#8217; 这类实体也原样留在 prompt 里。

纯函数，无 I/O。
"""
from __future__ import annotations

import html
import re
import unicodedata

CHUNK_CHARS = 3500  # 单次 LLM 调用的正文上限（旧管线是 3000 且直接截断，不续读）

_SCRIPT_LIKE = re.compile(r"(?is)<(script|style|noscript|svg|template)\b.*?</\s*\1\s*>")
_BLOCK_END = re.compile(
    r"(?is)</(?:p|div|li|ul|ol|h[1-6]|tr|table|blockquote|section|article|header|footer|dd|dt|pre|figcaption|aside)>"
    r"|<br\s*/?>"
)
_ANY_TAG = re.compile(r"(?s)<[^>]+>")
_TAG_LIKE = re.compile(r"</?[a-zA-Z][^>]*>")
_INNER_WS = re.compile(r"[ \t\f\v\u00a0\u3000]+")
_SENTENCE_END = re.compile(r"[.!?。！？][\"'”’)）]?")

# WordPress feed 页脚。只认明确以 "The post …" / "This article …" 开头的段落：
# 旧抓取器把整篇压成一行时，页脚粘在最后一句后面（见 _INLINE_FOOTER），
# 这时段落级规则若写宽了会把整段正文吃掉（Jazz Journal 实测踩过）。
_FOOTERS = (
    re.compile(r"^The post .+? (?:first appeared|appeared first) on .+\.$"),
    re.compile(r"^This (?:article|post|entry) (?:first |originally )?appeared (?:on|in) .+\.$"),
)
_WP_TITLE = re.compile(r"The post (.+?) (?:first appeared|appeared first) on .+\.$")
# 旧抓取器把整篇压成一行，页脚会粘在最后一句后面（"…unguarded. The post X first appeared on Y."）
_INLINE_FOOTER = re.compile(r"\s+The post .+ (?:first appeared|appeared first) on .+\.$")


def html_to_text(raw: str) -> str:
    """HTML（或已是纯文本）→ 纯文本。块级标签处断段，实体全部解码。"""
    if not raw:
        return ""
    s = str(raw)
    if _TAG_LIKE.search(s):  # 没有标签就不再动它，避免把 "a < b … > c" 当标签吃掉
        s = _SCRIPT_LIKE.sub(" ", s)
        s = _BLOCK_END.sub("\n\n", s)
        s = _ANY_TAG.sub("", s)
    s = html.unescape(s)
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    s = s.replace("\u00a0", " ").replace("\u3000", " ")
    s = s.replace("\u200b", "").replace("\ufeff", "")
    out: list[str] = []
    for line in s.split("\n"):
        line = _INNER_WS.sub(" ", line).strip()
        if line:
            out.append(line)
        elif out and out[-1] != "":
            out.append("")
    while out and out[-1] == "":
        out.pop()
    return "\n".join(out)


def paragraphs(text: str) -> list[str]:
    """按空行切段；没有空行的旧正文按单换行切。"""
    if not text:
        return []
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    if len(paras) == 1 and "\n" in paras[0]:
        paras = [p.strip() for p in paras[0].split("\n") if p.strip()]
    return paras


def is_feed_footer(paragraph: str) -> bool:
    return any(rx.match(paragraph.strip()) for rx in _FOOTERS)


def strip_feed_boilerplate(text: str) -> tuple[str, int]:
    """剥掉结尾的 feed 页脚。返回 (正文, 剥掉的段数)。

    两种形态：分段正文里页脚是独立的一段；旧抓取器压成一行的正文里它粘在最后一句后面。
    """
    paras = paragraphs(text)
    removed = 0
    while paras and removed < 3 and is_feed_footer(paras[-1]):
        paras.pop()
        removed += 1
    out = "\n\n".join(paras)
    if removed == 0:
        cut = _INLINE_FOOTER.sub("", out)
        if cut != out:
            out, removed = cut, 1
    return out, removed


def title_from_feed_footer(text: str) -> str:
    """WordPress feed 页脚里带着原始标题："The post X first appeared on Y."。"""
    m = _WP_TITLE.search(text or "")
    return m.group(1).strip() if m else ""


def _split_long_paragraph(p: str, max_chars: int) -> list[str]:
    """超过上限的单段（旧抓取器把整篇压成一行的那种）在句末硬切。"""
    if len(p) <= max_chars:
        return [p]
    pieces: list[str] = []
    rest = p
    while len(rest) > max_chars:
        window = rest[:max_chars]
        ends = list(_SENTENCE_END.finditer(window, int(max_chars * 0.6)))
        cut = ends[-1].end() if ends else max_chars
        pieces.append(rest[:cut].strip())
        rest = rest[cut:].strip()
    if rest:
        pieces.append(rest)
    return pieces


def chunk_text(text: str, max_chars: int = CHUNK_CHARS) -> list[str]:
    """把正文切成每块 ≤ max_chars 的若干块：按段落打包，超长单段在句末硬切。不丢字。"""
    text = (text or "").strip()
    if not text:
        return []
    chunks: list[str] = []
    cur = ""
    for p in paragraphs(text):
        for piece in _split_long_paragraph(p, max_chars):
            if cur and len(cur) + 2 + len(piece) > max_chars:
                chunks.append(cur)
                cur = ""
            cur = f"{cur}\n\n{piece}" if cur else piece
    if cur:
        chunks.append(cur)
    return chunks


def norm_match(s: str) -> str:
    """证据 / 名字校验用的归一化：NFKC + casefold，只留字母数字（CJK 的字保留）。

    弯引号、破折号、全角半角、标点差异都不影响子串匹配。
    """
    s = unicodedata.normalize("NFKC", s or "").casefold()
    return "".join(ch for ch in s if ch.isalnum())
