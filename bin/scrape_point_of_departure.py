#!/usr/bin/env python3
"""
scrape_point_of_departure.py — Scrape Point of Departure (PoD), the
improvised/creative music journal (https://pointofdeparture.org/), for the
current issue (PoD95, June 2026).

Strategy:
  - PoD has no RSS feed. The table-of-contents page (/Content.html) lists all
    article URLs for the current issue.
  - There are two layout families:
      1) Article / feature pages (PageOne, Hanes, Henkin, Ezz-thetics) —
         P0 is the title, P1 is the byline, P2+ is body text.
      2) Moment's Notice single-review page (PoD95MomentsNotice.html) —
         P0/P1 are headers, P2 is the <em>Artist<br><strong>Album</strong>
         <br>Label</em> header, P4+ is body, last body paragraph contains
         `<br><em>–ReviewerName</em>`.
      3) Multi-review aggregator pages (PoD95MoreMoments2.html) — chunks of
         [header <em>, body paragraphs], separated by <p>&nbsp;</p>.
      4) Book review page (PoD95Leroy.html, linked from PoD95BookCooks) —
         P0 = "The Book Cooks / Excerpt from", P1 = book title / author /
         publisher, body paragraphs separated by "***" markers.
  - The site is JS-rendered; every page fetch goes through Camoufox on
    localhost:9377. We reuse ONE tab across all navigations.

CLI:
  --days N              (default 1.5)  — hard cutoff window in days
  --ref-date YYYY-MM-DD (optional)    — override reference date (default: today UTC)
  --out-file PATH       (optional)    — also write JSON here

Output JSON shape:
  { "meta": {...}, "items": [...] }
"""
import argparse
import html as html_mod
import json
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone, timedelta

# ── Configuration ──────────────────────────────────────────────────────
CAMOFOX_BASE = "http://127.0.0.1:9377"
CAMOFOX_API_KEY = "REDACTED_CAMOUFOX_KEY"
SITE_BASE = "https://pointofdeparture.org"
LIST_URL = f"{SITE_BASE}/Content.html"

SITE_ID = "point_of_departure"
SOURCE = "Point of Departure"
TAGS_DEFAULT = "improvised music,creative music,jazz"

# Issue detection: PoD publishes a new issue ~every 2 months. The listing
# page advertises "Issue NN - <Month> <Year>" near the top. We detect it at
# runtime so the scraper auto-follows new issues (PoD95, PoD96, …).
LISTING_ISSUE_RE = re.compile(
    r"Issue\s+(\d+)\s*[-–]\s*([A-Za-z]+)\s+(\d{4})",
    re.I,
)
# Maps English month name → (zero-padded MM, abbreviated MM) used in
# ISSUE_DATE label and PUB_DATE month string.
_MONTHS = {
    "January": ("01", "Jan"), "February": ("02", "Feb"), "March": ("03", "Mar"),
    "April": ("04", "Apr"), "May": ("05", "May"), "June": ("06", "Jun"),
    "July": ("07", "Jul"), "August": ("08", "Aug"), "September": ("09", "Sep"),
    "October": ("10", "Oct"), "November": ("11", "Nov"), "December": ("12", "Dec"),
}

USER_ID = "scraper_pod"
SESSION_KEY = "session_pod"

# Filter non-music releases (BLU-RAY / UHD / VOD / DVD tags in any text)
NON_MUSIC_RE = re.compile(r"\((?:BLU-RAY|BLU-RAY REVIEW|UHD|VOD|DVD)\)", re.I)

# Listing regex from spec.
# Content.html emits both /PoD<NN>/PoD<NN>X.html (absolute-ish) and
# PoD<NN>/PoD<NN>X.html (relative). Match either with a tolerant pattern.
# Filled at runtime with the current issue number.
ARTICLE_HREF_RE = re.compile(r"(?:^|/)PoD\d+/PoD\d+[A-Za-z0-9_-]+\.html$")

# Byline regex (em-dash prefix inside <em>...</em>)
BYLINE_RE = re.compile(r"<em>\s*[–\-]\s*([^<]+?)\s*</em>", re.I)
BYLINE_PLAIN_RE = re.compile(r"^[–\-]\s*(.+?)\s*$")

# Aggregator (multi-review) page filenames — cap at 2 listing pages per spec.
# Filled at runtime with the current issue number. MomentsNotice.html is
# itself a single-review page; MoreMoments2 is the first true multi-review
# aggregator page. We intentionally exclude MoreMoments3 and MoreMoments4.
AGGREGATOR_PAGES: list[str] = []


# ── Camoufox REST helpers ──────────────────────────────────────────────
def _api(method: str, path: str, body: dict | None = None, timeout: int = 90,
         _retries: int = 0) -> dict:
    """Single JSON request to the Camoufox REST server with Bearer auth.

    POST /tabs occasionally returns HTTP 500 from the Playwright handshake
    even though the tab is actually created (quirk of @askjo/camofox-browser
    server.js — the race between tabId allocation and the page-load
    bootstrap). Recover by listing tabs filtered by userId and reusing the
    orphan. Retry POST /tabs at most twice on 500 before falling back to
    GET /tabs?userId=...
    """
    url = f"{CAMOFOX_BASE}{path}"
    data = json.dumps(body).encode("utf-8") if body else None
    headers = {"Authorization": f"Bearer {CAMOFOX_API_KEY}"}
    if data:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        url, data=data, method=method,
        headers=headers,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body_text = e.read().decode()[:500]
        # Retry POST /tabs once on 500 — usually succeeds second try
        if e.code == 500 and method == "POST" and path == "/tabs" and _retries < 2:
            sys.stderr.write(f"[WARN] POST /tabs 500'd; retry {_retries + 1}/2\n")
            time.sleep(1)
            return _api(method, path, body, timeout, _retries=_retries + 1)
        sys.stderr.write(f"[ERROR] HTTP {e.code} on {method} {path}: {body_text}\n")
        raise
    except Exception as e:
        sys.stderr.write(f"[ERROR] {method} {path}: {e}\n")
        raise


def _close_tab(tab_id: str) -> None:
    """Best-effort tab close (ignore errors)."""
    try:
        _api("DELETE", f"/tabs/{tab_id}", {"userId": USER_ID})
    except Exception as e:
        sys.stderr.write(f"[WARN] failed to close tab {tab_id}: {e}\n")


def _sanity_check_tab(tab_id: str) -> bool:
    """Probe a tab with /evaluate to see if it's still alive.

    A 500/403 from /evaluate means the session is dead and we need a
    fresh tab — per @askjo/camofox-browser quirk #2.
    """
    try:
        resp = _api("POST", f"/tabs/{tab_id}/evaluate",
                    {"expression": "1+1", "userId": USER_ID}, timeout=15)
        return resp.get("ok") is True or "result" in resp
    except Exception as e:
        sys.stderr.write(f"[WARN] tab {tab_id} sanity-check failed: {e}\n")
        return False


def _get_or_create_tab(url: str, max_attempts: int = 3) -> str | None:
    """Create a fresh tab, recovering from 500s by listing existing tabs.

    Quirks handled (from camofox-server experience):
      1) POST /tabs can 500 even though the tab is created — fall back to
         GET /tabs?userId=<USER_ID>&sessionKey=<SESSION_KEY> and reuse it.
         BUT the recovered tab may be from a torn-down session; if its
         /evaluate fails we close it and try a fresh POST with a NEW
         userId so we never collide with the stale session.
      2) If GET also fails, try a brand-new userId so we never collide
         with a stale session.
    """
    last_err = None
    # Track userIds we've already used so we don't reuse a stale session
    used_user_ids: list[str] = []
    for attempt in range(max_attempts):
        user_id = USER_ID if attempt == 0 else f"{USER_ID}_v{attempt + 1}"
        used_user_ids.append(user_id)
        # First try POST /tabs
        try:
            tab_resp = _api("POST", "/tabs", {
                "userId": user_id,
                "sessionKey": SESSION_KEY,
                "url": url,
            })
            tab_id = tab_resp.get("tabId")
            if tab_id:
                if _sanity_check_tab(tab_id):
                    return tab_id
                sys.stderr.write(f"[WARN] fresh tab {tab_id} failed sanity check; closing\n")
                _close_tab(tab_id)
                continue
            sys.stderr.write(f"[WARN] POST /tabs attempt {attempt + 1}: no tabId in {tab_resp}\n")
        except Exception as e:
            last_err = e
            sys.stderr.write(f"[WARN] POST /tabs attempt {attempt + 1} failed: {e}\n")
            time.sleep(1)
            # Recover: a tab might have been created despite the 500
            try:
                lst = _api("GET", f"/tabs?userId={user_id}", timeout=10)
                tabs = lst.get("tabs") or []
                if tabs:
                    tid = tabs[0].get("tabId")
                    if tid and _sanity_check_tab(tid):
                        sys.stderr.write(f"[INFO] Recovered tab {tid} via GET /tabs\n")
                        return tid
                    if tid:
                        sys.stderr.write(f"[WARN] recovered tab {tid} failed sanity; closing\n")
                        _close_tab(tid)
            except Exception as e2:
                sys.stderr.write(f"[WARN] GET /tabs recovery failed: {e2}\n")
    sys.stderr.write(f"[ERROR] All {max_attempts} tab-creation attempts failed: {last_err}\n")
    return None


# ── JS expressions (run inside the browser) ────────────────────────────
# JS to enumerate article links from /Content.html
# Wrapped as IIFE so Playwright evaluates and returns the result
LISTING_JS = r"""
(() => {
    const anchors = document.querySelectorAll('a[href]');
    const out = [];
    for (const a of anchors) {
        const href = a.getAttribute('href') || '';
        out.push({
            href: href,
            text: (a.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 200)
        });
    }
    // Also capture the body innerText (truncated) so we can detect the
    // current issue banner ("Issue NN - <Month> <Year>").
    const bodyText = (document.body && document.body.innerText) || '';
    return { anchors: out, bodyText: bodyText.slice(0, 5000) };
})()
"""

# JS to extract a page's structured paragraph dump.
# Returns: { title, paragraphs: [{i, html, text, is_blank}], href }
# Wrapped as IIFE so Playwright evaluates and returns the result
PAGE_JS = r"""
(() => {
    const ps = document.querySelectorAll('p');
    const out = [];
    for (let i = 0; i < ps.length; i++) {
        const t = (ps[i].innerText || '').replace(/\s+/g, ' ').trim();
        const h = (ps[i].innerHTML || '').trim();
        out.push({
            i: i,
            html: h,
            text: t,
            is_blank: t.length === 0,
            is_nbsp_only: /^(&nbsp;|\s|&amp;nbsp;)+$/i.test(h)
        });
    }
    return {
        title: document.title || '',
        url: location.href,
        paragraphs: out
    };
})()
"""


# ── Parsing helpers ────────────────────────────────────────────────────
def normalize_href(href: str) -> str:
    """Return a fully-qualified PoD URL for a Content.html-relative href.

    The listing emits hrefs like `PoD95/PoD95PageOne.html` (relative) and
    the issue lives at `/PoD95/`. We must avoid prepending `/PoD95/` when
    the href already includes the `PoD95/` directory.
    """
    if not href:
        return ""
    if href.startswith("http://") or href.startswith("https://"):
        return href
    if href.startswith("/"):
        return f"{SITE_BASE}{href}"
    # href is relative. If it already starts with "PoD<NN>/" (or any
    # subdirectory), resolve against SITE_BASE root, not against /PoD<NN>/.
    if "/" in href:
        return f"{SITE_BASE}/{href}"
    # Bare filename like "PoD95MomentsNotice.html" — assume it's a PoD asset.
    # Detect issue number from filename; fall back to "PoD" prefix otherwise.
    m = re.match(r"^(PoD\d+)", href)
    if m:
        return f"{SITE_BASE}/{m.group(1)}/{href}"
    return f"{SITE_BASE}/{href}"


def parse_aggregator_page(paragraphs: list[dict], page_url: str) -> list[dict]:
    """
    Split a multi-review aggregator page into individual review chunks.

    The aggregator pages have:
        P0: page title (e.g. "Moment's Notice")
        P1: subtitle (e.g. "Reviews of Recent Media (continued)")
        then repeating blocks of:
            [<em>Artist<br><strong>Album</strong><br>Label</em>, body...]
        separated by <p>&nbsp;</p> separators.
        Pn-1: "> More Moment's Notice"
        Pn:   "> back to contents"

    Each chunk has:
        - First paragraph is the header <em>Artist<br><strong>Album</strong>...
        - Followed by 3-6 body paragraphs
        - Last body paragraph ends with `<br><em>–ReviewerName</em>`

    Returns a list of dicts:
        { artist, album, label, reviewer, body, raw_html }
    """
    chunks = []
    current = []

    for p in paragraphs:
        text = p["text"]
        html = p["html"]

        # Skip the page-level title + subtitle
        if p["i"] == 0 or p["i"] == 1:
            continue

        # Separator: <p>&nbsp;</p> with blank text — closes current chunk
        if p["is_blank"] and p["is_nbsp_only"]:
            if current:
                chunks.append(current)
                current = []
            continue

        # Navigation / footer paragraphs: blank, or "More Moment's Notice" / "back to"
        if not text:
            # Blank paragraph that's not &nbsp; — also a separator
            if current:
                chunks.append(current)
                current = []
            continue
        if text.startswith(">") and ("back to" in text.lower() or "more" in text.lower()):
            if current:
                chunks.append(current)
                current = []
            continue
        # Image-only paragraph (starts with <img)
        if html.lstrip().startswith("<img"):
            # Attach image info to current chunk's first body paragraph
            if current:
                current.append({"i": p["i"], "html": html, "text": text, "is_blank": False, "is_nbsp_only": False})
            continue

        current.append(p)

    # Flush trailing chunk
    if current:
        chunks.append(current)

    # Convert each chunk to a review dict
    reviews = []
    for chunk in chunks:
        if not chunk:
            continue
        header = chunk[0]
        body_paras = chunk[1:]

        # Extract artist/album/label from header HTML
        # Header pattern: <em>Artist<br><strong>Album</strong><br>Label/Catalog</em>
        h_html = header["html"]
        # Strong text = album
        m_album = re.search(r"<strong[^>]*>(.*?)</strong>", h_html, re.S | re.I)
        album = ""
        if m_album:
            album = re.sub(r"<[^>]+>", "", m_album.group(1)).strip()

        # All em content (artist + label)
        m_em = re.search(r"<em[^>]*>(.*?)</em>", h_html, re.S | re.I)
        if m_em:
            em_inner = m_em.group(1)
            # Split on <br>
            parts = re.split(r"<br\s*/?>", em_inner, flags=re.I)
            clean = []
            for pt in parts:
                t = re.sub(r"<[^>]+>", "", pt).strip()
                if t:
                    clean.append(t)
            # clean[0] = artist, clean[1] = album (from <strong>), clean[2] = label
            artist = clean[0] if len(clean) >= 1 else ""
            if not album and len(clean) >= 2:
                album = clean[1]
            label = clean[2] if len(clean) >= 3 else (clean[1] if len(clean) == 2 and not album else "")
        else:
            artist = header["text"].split("\n")[0].strip() if header["text"] else ""
            label = ""

        # Concatenate body paragraphs
        body_texts = []
        reviewer = ""
        for bp in body_paras:
            t = bp["text"]
            if not t:
                continue
            # Extract byline if present (last <em>–Name</em> in paragraph HTML)
            m_by = BYLINE_RE.search(bp["html"])
            if m_by:
                reviewer = m_by.group(1).strip()
                # Strip the byline marker from the rendered text
                t = re.sub(r"\s*[–\-]\s*[A-Z][\w .’'-]+\s*$", "", t).strip()
            body_texts.append(t)
        body = "\n\n".join(body_texts).strip()

        reviews.append({
            "artist": artist,
            "album": album,
            "label": label,
            "reviewer": reviewer,
            "body": body,
        })

    return reviews


def parse_single_review_page(paragraphs: list[dict], page_url: str, page_title: str) -> dict:
    """
    Parse a single-review page (MomentsNotice.html style).

    Layout:
        P0: <span><strong>"Moment's Notice"</strong></span>           (title)
        P1: <span><strong>Reviews of Recent Media</strong></span>    (subtitle)
        P2: <em>Artist<br><strong>Album</strong><br>Label</em>       (header)
        P3: blank
        P4..Pn-1: body paragraphs
        Pn: "> back to contents" or "> More..."
    """
    artist, album, label, reviewer = "", "", "", ""
    body_paras = []

    for p in paragraphs:
        text = p["text"]
        html = p["html"]

        # Skip the title and subtitle
        if p["i"] == 0 or p["i"] == 1:
            continue

        # Stop at navigation
        if text.startswith(">") and ("back to" in text.lower() or "more" in text.lower()):
            break

        # Header: <em>Artist<br><strong>Album</strong><br>Label</em>
        if not artist and "<em" in html.lower() and "<strong" in html.lower() and p["i"] <= 4:
            m_album = re.search(r"<strong[^>]*>(.*?)</strong>", html, re.S | re.I)
            if m_album:
                album = re.sub(r"<[^>]+>", "", m_album.group(1)).strip()
            m_em = re.search(r"<em[^>]*>(.*?)</em>", html, re.S | re.I)
            if m_em:
                em_inner = m_em.group(1)
                parts = re.split(r"<br\s*/?>", em_inner, flags=re.I)
                clean = []
                for pt in parts:
                    t = re.sub(r"<[^>]+>", "", pt).strip()
                    if t:
                        clean.append(t)
                artist = clean[0] if clean else ""
                if not album and len(clean) >= 2:
                    album = clean[1]
                label = clean[2] if len(clean) >= 3 else ""
            continue

        # Blank or image-only — skip
        if not text:
            continue
        if html.lstrip().startswith("<img"):
            continue

        # Body paragraph; check for byline
        m_by = BYLINE_RE.search(html)
        if m_by:
            reviewer = m_by.group(1).strip()
            text = re.sub(r"\s*[–\-]\s*[A-Z][\w .’'-]+\s*$", "", text).strip()
        if text:
            body_paras.append(text)

    body = "\n\n".join(body_paras).strip()
    return {
        "artist": artist,
        "album": album,
        "label": label,
        "reviewer": reviewer,
        "body": body,
    }


def parse_feature_page(paragraphs: list[dict], page_title: str) -> dict:
    """
    Parse a feature (column / interview) page: PageOne, Hanes, Henkin,
    Ezz-thetics.

    Layout:
        P0: column name in <strong> (e.g. "Page One", "Bass on Top")
        P1: byline ("by X" or "a column by\nX")
        P2: article title in <strong> (e.g. "Miles & Trane") — optional,
            some pages go straight to body after P1
        P3..Pn-1: body
        Pn-1 / Pn: "© 2026 X" then "> back to contents"

    The article title (P2 <strong>) is returned as ``album`` so feature
    items get meaningful titles instead of "未知专辑".
    """
    body_paras = []
    reviewer = ""
    article_title = ""
    # P0 is usually a short column name ("Page One", "Bass on Top", etc.)
    # but on Hanes-style pages P0 IS the article title (longer <strong>).
    # Sniff it here so the loop body can distinguish.
    _p0_is_long_title = False
    if paragraphs and "<strong" in paragraphs[0].get("html", "").lower():
        p0_len = len(paragraphs[0].get("text", ""))
        # Column names are ≤25 chars ("The Book Cooks" = 15);
        # article titles are longer.
        _p0_is_long_title = p0_len > 25

    for p in paragraphs:
        text = p["text"]
        html = p["html"]

        # Skip the column-name row (P0) unless P0 is itself the article title
        # (Hanes-style: "Simon Hanes: Transgressive Obsession").
        if p["i"] == 0:
            if not _p0_is_long_title:
                continue
            # For Hanes-style pages P0 IS the article title — fall through
            # to the article-title detection below instead of continue.

        # Skip navigation
        if text.startswith(">") and ("back to" in text.lower() or "more" in text.lower()):
            break

        # Skip blank
        if not text:
            continue

        # Detect byline ("by X" on P1 or P2, or "a column by\nX" with newline)
        if p["i"] in (1, 2) and re.match(r"^(a column by|by)\b", text, re.I):
            # Strip the leading "by" / "a column by"
            cleaned = re.sub(r"^(a column by|by)\s*", "", text, flags=re.I).strip()
            # Take the first name token
            reviewer = cleaned.split("\n")[0].strip()
            continue

        # Article title: the first <strong> paragraph that isn't the
        # column name (P0) or the byline, and is short enough to be a
        # title (≤120 chars).  Use it as ``album``.
        if not article_title and "<strong" in html.lower() and len(text) < 120:
            # Strip any leading/trailing <strong> wrappers for clean output
            article_title = re.sub(r"<[^>]+>", "", html).strip()
            # Decode HTML entities (&amp; → & etc.)
            article_title = html_mod.unescape(article_title)
            # Avoid re-treating this as body text
            continue

        # Copyright line at end
        if "©" in text and re.match(r"^©\s*\d{4}", text):
            continue

        body_paras.append(text)

    body = "\n\n".join(body_paras).strip()
    return {
        "artist": "",
        "album": article_title,
        "label": "",
        "reviewer": reviewer,
        "body": body,
    }


def parse_book_review_page(paragraphs: list[dict], page_url: str, page_title: str) -> dict:
    """
    Parse a single book-review page (e.g. PoD95Leroy.html).

    Layout (observed):
        P0: "The Book Cooks\nExcerpt from"
        P1: "Book Title:\nSubtitle\nAuthor\n(Publisher; City)"
        P2: blank (&nbsp;)
        P3+: body sections separated by "***" markers
        Pn-2: "© 2026 Author"
        Pn-1: blank
        Pn:   "> Order Book Here"
        Pn+1: "> back to The Book Cooks"

    P1 is rendered by innerText as a single space-joined string, so we
    parse the raw HTML instead and split on `<br>` to recover title /
    subtitle / author / publisher lines.
    """
    artist, album, label, reviewer = "", "", "", ""
    body_paras: list[str] = []

    if len(paragraphs) >= 2:
        h_html = paragraphs[1]["html"]
        # Split header HTML on <br> tags, then strip remaining HTML.
        parts = re.split(r"<br\s*/?>", h_html, flags=re.I)
        lines: list[str] = []
        for pt in parts:
            t = re.sub(r"<[^>]+>", "", pt).strip()
            if t:
                lines.append(t)
        # Heuristic for Book Cooks header:
        #   - Lines inside <strong>/<em> are title fragments
        #     (PoD often splits the title across <br>s for line wrap)
        #   - Lines after the closing </strong>/</em> are author lines
        #   - Lines that look like "(publisher; city)" are the label
        # Recover the title block directly from the HTML: everything
        # between the outermost <strong>...</strong> tags.
        title_lines: list[str] = []
        author_lines: list[str] = []
        pub_lines: list[str] = []
        # Find the title from the <strong> block in HTML (handles <br>s)
        m_strong = re.search(r"<strong[^>]*>(.*?)</strong>", h_html, re.S | re.I)
        if m_strong:
            title_html = m_strong.group(1)
            # Strip nested tags (<em>, <br>) and split on <br>
            for pt in re.split(r"<br\s*/?>", title_html, flags=re.I):
                t = re.sub(r"<[^>]+>", "", pt).strip()
                if t:
                    title_lines.append(t)
        # After the </strong>, the next non-empty line(s) before any
        # parenthetical are the author.
        # Find the slice of h_html after </strong>
        if m_strong:
            tail = h_html[m_strong.end():]
        else:
            tail = h_html
        for pt in re.split(r"<br\s*/?>", tail, flags=re.I):
            t = re.sub(r"<[^>]+>", "", pt).strip()
            if not t:
                continue
            if t.startswith("(") and t.endswith(")"):
                pub_lines.append(t.strip("()"))
            else:
                author_lines.append(t)
        album = " ".join(title_lines).strip()
        reviewer = " ".join(author_lines).strip()
        label = " ".join(pub_lines).strip()

    for p in paragraphs:
        text = p["text"]
        html = p["html"]

        # Skip the cover header paragraphs
        if p["i"] in (0, 1):
            continue

        # Stop at navigation
        if text.startswith(">") and ("back to" in text.lower() or "order" in text.lower()):
            break

        # Skip "***" separators
        if text.strip() == "***":
            continue

        # Skip blank
        if not text:
            continue

        # Copyright line
        if "©" in text and re.match(r"^©\s*\d{4}", text):
            continue

        body_paras.append(text)

    body = "\n\n".join(body_paras).strip()
    return {
        "artist": artist,
        "album": album,
        "label": label,
        "reviewer": reviewer,
        "body": body,
    }


def is_aggregator_url(url: str, agg_pages: list[str]) -> bool:
    """True if this URL points at one of the Moment's Notice multi-review pages."""
    return any(url.endswith(fn) for fn in agg_pages)


def is_book_review_url(url: str, issue_str: str) -> bool:
    """Heuristic: per-book review pages are linked from PoD{issue}BookCooks.html.

    The BookCooks index links to a single review page (e.g. PoD96Schackman.html
    for PoD96, PoD95Leroy.html for PoD95). The author suffix varies, so we
    match by the BookCooks link only — not by the suffix (which would
    over-match interview pages like PoD96Bernstein.html).
    """
    return f"/{issue_str}BookCooks" in url


def non_music(artist: str, album: str, body: str) -> bool:
    """Return True if any text field flags this as non-music (BLU-RAY/UHD/VOD/DVD)."""
    blob = f"{artist}\n{album}\n{body}"
    return bool(NON_MUSIC_RE.search(blob))


# ── Item builder ───────────────────────────────────────────────────────
def build_item(*, url: str, item_type: str, artist: str, album: str,
               label: str, reviewer: str, body: str,
               pub_date: str, title: str = "") -> dict | None:
    """Assemble a standardized JSON item. Returns None if non-music."""
    # album/artist/label are extracted from innerHTML by regex tag-stripping,
    # which leaves HTML entities behind (e.g. "Roots &amp; Byways").
    # Decode them so downstream matching/scoring sees the real title.
    artist = html_mod.unescape(artist).strip()
    album = html_mod.unescape(album).strip()
    label = html_mod.unescape(label).strip()

    if non_music(artist, album, body):
        sys.stderr.write(f"  SKIP (non-music): {artist} – {album}\n")
        return None

    excerpt = body[:500]
    return {
        # 页面的原始标题。合集页会被拆成多条共用 URL 的条目，接入层按 URL 合并时靠它认出这是同一篇
        "title": html_mod.unescape(title).strip(),
        "album": album,
        "artist": artist,
        "score": None,
        "url": url,
        "source": SOURCE,
        "pub_date": pub_date,
        "tags": TAGS_DEFAULT,
        "excerpt": excerpt,
        "body": body,
        "site_id": SITE_ID,
        "crawl_status": "ok",
        "type": item_type,
        "label": label,
        "reviewer": reviewer,
    }


# ── Main ───────────────────────────────────────────────────────────────
def main() -> None:
    parser = argparse.ArgumentParser(description="Scrape Point of Departure (PoD)")
    parser.add_argument("--days", type=float, default=1.5,
                        help="Hard cutoff window in days (default 1.5 = 36h)")
    parser.add_argument("--ref-date", type=str, default=None,
                        help="Reference date YYYY-MM-DD (default: today UTC)")
    parser.add_argument("--out-file", type=str, default=None,
                        help="Also write JSON output to this path")
    args = parser.parse_args()

    now = datetime.now(timezone.utc)
    if args.ref_date:
        ref_date = datetime.strptime(args.ref_date, "%Y-%m-%d").date()
    else:
        ref_date = now.date()
    cutoff_date = ref_date - timedelta(days=args.days)
    cutoff_iso = cutoff_date.isoformat()

    sys.stderr.write(
        f"PoD scraper — Now: {now.isoformat()}, Ref: {ref_date.isoformat()}, "
        f"Cutoff: {cutoff_iso}, Days: {args.days}\n"
    )

    # ── Step 1: open a tab on the listing page (just to enumerate URLs) ───
    # NOTE: per camofox-server quirk, POST /tabs/{id}/navigate often
    # 500s on session-timeout — it's much more reliable to use a FRESH
    # tab for every URL we visit. So we use this initial tab ONLY to
    # enumerate the listing, then create fresh tabs for each article.
    list_tab_id = _get_or_create_tab(LIST_URL)
    if not list_tab_id:
        sys.stderr.write("ERROR: Failed to create listing tab\n")
        result = {"meta": {"total": 0, "scraped_at": now.isoformat(),
                            "cutoff_date": cutoff_iso, "site": SITE_ID,
                            "issue": None, "issue_date": None},
                  "items": []}
        _emit(result, args.out_file)
        sys.exit(1)

    all_items: list[dict] = []
    # Track every tab we open so we can clean up at the end
    open_tab_ids: list[str] = [list_tab_id]
    # Issue/runtime metadata — detected from the listing's "Issue NN - Month YYYY"
    # banner. ``pub_date`` uses the issue month (YYYY-MM) since exact day
    # granularity isn't available.
    issue_str = "PoD95"
    issue_date = "June2026"
    pub_date = "2026-06"
    try:
        time.sleep(2)

        # ── Step 2: enumerate article URLs from the listing ────────────
        resp = _api("POST", f"/tabs/{list_tab_id}/evaluate", {"expression": LISTING_JS, "userId": USER_ID})
        listing_data = resp.get("result") or {}
        anchors = listing_data.get("anchors") or []
        body_text = listing_data.get("bodyText") or ""
        sys.stderr.write(f"Found {len(anchors)} anchors on listing page\n")

        # Detect current issue from the listing's "Issue NN - <Month> <Year>" banner.
        m_issue = LISTING_ISSUE_RE.search(body_text)
        if m_issue:
            issue_num = m_issue.group(1).lstrip("0") or "0"
            month_name = m_issue.group(2).capitalize()
            year_str = m_issue.group(3)
            issue_str = f"PoD{issue_num}"
            month_mm, month_abbr = _MONTHS.get(month_name, ("01", month_name[:3]))
            issue_date = f"{month_abbr}{year_str}"  # e.g. "Sep2026"
            pub_date = f"{year_str}-{month_mm}"    # e.g. "2026-09"
            sys.stderr.write(
                f"Detected issue: {issue_str} ({month_name} {year_str}); "
                f"pub_date={pub_date}\n"
            )
        else:
            sys.stderr.write(
                "WARN: could not detect issue banner; defaulting to PoD95/2026-06\n"
            )
            issue_str = "PoD95"
            issue_date = "June2026"
            pub_date = "2026-06"

        # Build aggregator page filenames for this issue (capped at 2 per spec).
        agg_pages = [
            f"{issue_str}MomentsNotice.html",
            f"{issue_str}MoreMoments2.html",
        ]

        # Build article URL list
        article_urls: list[str] = []
        seen: set[str] = set()
        for a in anchors:
            href = a.get("href", "")
            if not href or not ARTICLE_HREF_RE.search(href):
                continue
            # Skip BookCooks (the index of book reviews) — handled separately
            if href.endswith("BookCooks.html"):
                continue
            # Skip the aggregator pages from auto-list — handled separately
            if any(href.endswith(fn) for fn in agg_pages):
                continue
            full = normalize_href(href)
            if full in seen:
                continue
            seen.add(full)
            article_urls.append(full)

        # Also fetch the aggregator pages (MomentsNotice single review +
        # MoreMoments2 multi-review aggregator) for the current issue.
        for fn in agg_pages:
            article_urls.append(f"{SITE_BASE}/{issue_str}/{fn}")

        # ── "The Book Cooks" (book excerpt) ──────────────────────────
        # The Book Cooks index (PoD{N}BookCooks.html) is linked from the
        # listing, but the per-book excerpt page (e.g. PoD96Schackman.html)
        # is linked ONLY from that index — so it never shows up in the
        # listing anchors. Fetch the index, discover the excerpt page(s),
        # and queue them; otherwise every book excerpt is silently lost.
        book_urls: list[str] = []
        book_index_url = f"{SITE_BASE}/{issue_str}/{issue_str}BookCooks.html"
        book_tab = _get_or_create_tab(book_index_url, max_attempts=2)
        if book_tab:
            open_tab_ids.append(book_tab)
            try:
                time.sleep(2)
                bresp = _api("POST", f"/tabs/{book_tab}/evaluate",
                             {"expression": LISTING_JS, "userId": USER_ID})
                for a in (bresp.get("result") or {}).get("anchors") or []:
                    href = a.get("href", "")
                    if not href:
                        continue
                    fname = href.rsplit("/", 1)[-1]
                    if not fname.startswith(issue_str) or not fname.endswith(".html"):
                        continue
                    if fname == f"{issue_str}BookCooks.html":
                        continue
                    book_urls.append(f"{SITE_BASE}/{issue_str}/{fname}")
            except Exception as e:
                sys.stderr.write(f"  WARN book index failed: {e}\n")
        sys.stderr.write(f"Book review pages found: {len(book_urls)}\n")
        for u in book_urls:
            article_urls.append(u)

        # De-duplicate while preserving order
        deduped: list[str] = []
        seen2: set[str] = set()
        for u in article_urls:
            if u not in seen2:
                seen2.add(u)
                deduped.append(u)
        article_urls = deduped

        sys.stderr.write(f"Article URLs to fetch ({len(article_urls)}):\n")
        for u in article_urls:
            sys.stderr.write(f"  - {u}\n")

        # ── Step 3: open a FRESH tab for each article ──────────────────
        # Per camofox-server quirk, POST /tabs/{id}/navigate often 500s
        # mid-session. Reusing the listing tab for navigation is fragile.
        # Open a new tab per article instead — slightly more overhead but
        # much more reliable.
        for i, url in enumerate(article_urls):
            sys.stderr.write(f"\n[{i + 1}/{len(article_urls)}] {url}\n")
            article_tab_id = _get_or_create_tab(url, max_attempts=2)
            if not article_tab_id:
                sys.stderr.write(f"  ERROR: could not open tab for {url}\n")
                blocked = build_item(
                    url=url, item_type="feature",
                    artist="", album="", label="", reviewer="",
                    body="", pub_date=pub_date,
                )
                if blocked is not None:
                    blocked["crawl_status"] = "blocked"
                    all_items.append(blocked)
                continue
            open_tab_ids.append(article_tab_id)

            try:
                time.sleep(2.5)
                resp = _api("POST", f"/tabs/{article_tab_id}/evaluate",
                            {"expression": PAGE_JS, "userId": USER_ID})
            except Exception as e:
                sys.stderr.write(f"  ERROR evaluating {url}: {e}\n")
                blocked = build_item(
                    url=url, item_type="feature",
                    artist="", album="", label="", reviewer="",
                    body="", pub_date=pub_date,
                )
                if blocked is not None:
                    blocked["crawl_status"] = "blocked"
                    all_items.append(blocked)
                continue

            data = resp.get("result") or {}
            title = data.get("title", "")
            paragraphs = data.get("paragraphs") or []
            sys.stderr.write(f"  title={title!r} paragraphs={len(paragraphs)}\n")

            # Branch on page type
            if is_aggregator_url(url, agg_pages):
                header_re = re.compile(r"<em[^>]*>.*?<strong[^>]*>", re.S | re.I)
                header_count = sum(
                    1 for p in paragraphs if header_re.search(p["html"])
                )
                if header_count <= 1:
                    parsed = parse_single_review_page(paragraphs, url, title)
                    item = build_item(
                        url=url, item_type="review",
                        artist=parsed["artist"], album=parsed["album"],
                        label=parsed["label"], reviewer=parsed["reviewer"],
                        body=parsed["body"],
                        pub_date=pub_date, title=title,
                    )
                    if item:
                        all_items.append(item)
                else:
                    reviews = parse_aggregator_page(paragraphs, url)
                    for r in reviews:
                        item = build_item(
                            url=url, item_type="review",
                            artist=r["artist"], album=r["album"],
                            label=r["label"], reviewer=r["reviewer"],
                            body=r["body"],
                            pub_date=pub_date, title=title,
                        )
                        if item:
                            all_items.append(item)
            elif url in book_urls:
                parsed = parse_book_review_page(paragraphs, url, title)
                item = build_item(
                    url=url, item_type="review",
                    artist=parsed["artist"], album=parsed["album"],
                    label=parsed["label"], reviewer=parsed["reviewer"],
                    body=parsed["body"],
                    pub_date=pub_date, title=title,
                )
                if item:
                    all_items.append(item)
            else:
                # Feature / column / interview page
                parsed = parse_feature_page(paragraphs, title)
                item = build_item(
                    url=url, item_type="feature",
                    artist=parsed["artist"], album=parsed["album"],
                    label=parsed["label"], reviewer=parsed["reviewer"],
                    body=parsed["body"],
                    pub_date=pub_date, title=title,
                )
                if item:
                    all_items.append(item)

        # ── Step 3b: one item per URL ──────────────────────────────────
        # Multi-review aggregator pages yield one chunk per review; the
        # downstream contract is one item per URL with the WHOLE page body
        # (rec_ingest/rec_llm split reviews themselves). Merge chunks in
        # order, keeping the first chunk's metadata.
        merged: list[dict] = []
        by_url: dict[str, dict] = {}
        for it in all_items:
            u = it.get("url", "")
            if u and u in by_url:
                tgt = by_url[u]
                chunk_body = (it.get("body") or "").strip()
                if chunk_body:
                    tgt["body"] = tgt["body"].rstrip() + "\n\n" + chunk_body
                continue
            by_url[u] = it
            merged.append(it)
        all_items = merged

        # ── Step 4: emit JSON ──────────────────────────────────────────
        result = {
            "meta": {
                "total": len(all_items),
                "scraped_at": now.isoformat(),
                "cutoff_date": f"{cutoff_iso}T00:00:00+00:00",
                "site": SITE_ID,
                "issue": issue_str,
                "issue_date": issue_date,
            },
            "items": all_items,
        }
        _emit(result, args.out_file)
        sys.stderr.write(f"\nTotal: {len(all_items)} items\n")

    finally:
        for tid in open_tab_ids:
            try:
                _api("DELETE", f"/tabs/{tid}", {"userId": USER_ID})
            except Exception as e:
                sys.stderr.write(f"WARNING: failed to close tab {tid}: {e}\n")
        sys.stderr.write(f"Closed {len(open_tab_ids)} tabs\n")


def _emit(result: dict, out_file: str | None) -> None:
    payload = json.dumps(result, indent=2, ensure_ascii=False)
    print(payload)
    if out_file:
        with open(out_file, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.write("\n")
        sys.stderr.write(f"Wrote {out_file}\n")


if __name__ == "__main__":
    main()