"""pytest 公共夹具。所有测试数据都来自 tests/fixtures/ 下的真实抓取样本，
不手写编造的"看起来像"数据。

- articles.jsonl        2026-12-02..04 三天保留数据里挑的 43 篇真实文章（旧抓取器原始字段）
- raw_rss_html.json     3 条真实 RSS 条目的 content:encoded 原文（未去标签）
- day_2026-12-04/       2026-12-04 当天真实的 rss_merged.json + html_reviews.json
- llm/                  真实 LLM 对样本文章的原始响应（按文章 URL 的 sha1 存放）
- recommend/            旧管线产出的真实日报（2026-12-02、2026-12-04 原件，未改动），给台账 / 渲染测试用

⚠️ 夹具不进 git：仓库是公开的，而夹具是 82 个站点的文章全文和带全文的 LLM 录制。它们只留在 amer1 的
<仓库>/tests/fixtures/ 下（.gitignore 排除）。没有夹具的机器上，读夹具的用例明确跳过，
不读夹具的纯单元测试（FIXTURE_FREE）照常跑。
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
REPO = TESTS.parent
FIX = TESTS / "fixtures"
REC = FIX / "recommend"            # 结构与仓库的 recommend/ 相同
if str(REPO / "bin") not in sys.path:
    sys.path.insert(0, str(REPO / "bin"))

# 有真实 LLM 录制的样本文章
RECORDED = ("ad_harold_budd", "mikiki_ghostkid", "tc_ravel_swapped", "acl_happiest",
            "bw_imda_news", "amn_intakt", "prog_gabriel")

# 不读夹具的纯单元测试模块（import 名）：夹具不在时也照常跑
FIXTURE_FREE = {"test_provider_budget", "test_rec_grammars", "test_rec_identity"}
HAVE_FIXTURES = (FIX / "articles.jsonl").exists() and (FIX / "day_2026-12-04" / "rss_merged.json").exists()


SKIP_REASON = ("tests/fixtures/ 不在本机：真实数据夹具只留在 amer1 上（不进公开仓库），"
               "重建方法见 SKILL.md「改代码后怎么验真」")


def need_fixtures():
    """读夹具之前先确认夹具在。夹具缺失是"跳过"，不是一串 FileNotFoundError。"""
    if not HAVE_FIXTURES:
        pytest.skip(SKIP_REASON)


@pytest.fixture(autouse=True)
def _real_fixtures_present(request):
    """兜底：直接按路径读夹具文件的用例（端到端等）在夹具缺失时也明确跳过。"""
    if not HAVE_FIXTURES and request.module.__name__ not in FIXTURE_FREE:
        pytest.skip(SKIP_REASON)


def load_jsonl(name: str) -> list[dict]:
    need_fixtures()
    lines = (FIX / name).read_text(encoding="utf-8").splitlines()
    return [json.loads(x) for x in lines if x.strip()]


def llm_path(url: str) -> Path:
    """真实 LLM 响应的存放位置：按文章 URL 的 sha1 前 16 位命名。"""
    need_fixtures()
    return FIX / "llm" / (hashlib.sha1(url.encode("utf-8")).hexdigest()[:16] + ".json")


@pytest.fixture(scope="session")
def articles() -> dict[str, dict]:
    """fixture_id → 真实抓取条目。"""
    need_fixtures()
    return {a["_fixture_id"]: a for a in load_jsonl("articles.jsonl")}


@pytest.fixture(scope="session")
def art(articles):
    def get(fid: str) -> dict:
        return dict(articles[fid])

    return get


@pytest.fixture(scope="session")
def raw_rss() -> list[dict]:
    need_fixtures()
    return json.loads((FIX / "raw_rss_html.json").read_text(encoding="utf-8"))


def replayed(art, fid: str):
    """用录制的真实响应回放一篇样本文章：返回 (Article, extract_article 的结果)。不联网。"""
    from rec_ingest import to_article
    from rec_llm import extract_article

    a = to_article(art(fid))
    rec = json.loads(llm_path(a["url"]).read_text(encoding="utf-8"))
    it = iter(c["raw"] for c in rec["chunks"])

    def caller(prompt):
        raw = next(it, None)
        return (raw, "replay") if raw is not None else (None, "all-failed", "录制里没有这一段")
    return a, extract_article(a, caller)


@pytest.fixture(scope="session")
def legacy_root(tmp_path_factory):
    """12-02、12-04 两份真实 v1 日报已经转换进本地台账库的 root（库在临时目录里，不碰夹具目录）。

    相当于生产上做过的一次性转换：python3 bin/rec_ledger.py --import。
    """
    import shutil
    from datetime import date

    from rec_ledger import import_markdown

    need_fixtures()
    root = tmp_path_factory.mktemp("legacy-ledger")
    shutil.copytree(REC, root / "recommend")
    assert import_markdown(root, date(2026, 12, 5)) == ["2026-12-02", "2026-12-04"]
    return root


@pytest.fixture(scope="session")
def processed_v2(art) -> dict:
    """由真实录制的响应构成的 v2 processed.json（2026-12-04），结构与 daily_pipeline 写出的一致。"""
    import daily_pipeline as dp

    proc = {"meta": {"schema": 2, "date": "2026-12-04", "history_dropped": 0,
                     "llm": {"calls": 9, "input_tokens": 20000, "output_tokens": 60000, "thinking_tokens": 45000,
                             "seconds": 600.0, "provider": "replay"}},
            "articles": {}}
    for fid in RECORDED:
        a, res = replayed(art, fid)
        proc["articles"][a["key"]] = dp._article_record(a, res)
    return proc
