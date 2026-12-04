"""假的 anthropic SDK：不联网。按 prompt 里的文章 URL 回放 tests/fixtures/llm/ 下录制的真实响应。

给端到端测试（tests/test_pipeline_e2e.py）用：把 daily_pipeline.py 当子进程跑起来，
provider_failover.py `import anthropic` 时拿到的是这个模块（靠 PYTHONPATH）。

环境变量：
  FAKE_ANTHROPIC_LOG   每次调用追加一行 JSON：{url, max_tokens, part, result}
  FAKE_ANTHROPIC_MODE  recorded         没有录制响应的文章 → 返回一条通用的"新闻"响应（默认）
                       quota            一律抛真实的 429 文本（Token Plan 用量上限）——配额是 provider 级的：
                                        报一次就进入冷却，整个进程只打一次
                       allfail          一律抛网络错误（会走完 RETRIES 次重试，慢；只在小样本上用）
                       fail-unrecorded  有录制的照常回放，没录制的抛真实的 400（单篇的、不可重试的错误：
                                        不重试、不冷却，所以每个块打一次）
  FAKE_ANTHROPIC_SLEEP 每次调用前睡几秒（测 flock）
"""
import hashlib
import json
import os
import re
import time
from pathlib import Path

FIX_LLM = Path(__file__).resolve().parents[2] / "fixtures" / "llm"      # tests/fixtures/llm
_URL_RE = re.compile(r"^链接: (\S+)$", re.M)
_TITLE_RE = re.compile(r"^标题: (.+)$", re.M)
_PART_RE = re.compile(r"这是长文章的第 (\d+)/(\d+) 段")

# 2026-12-04 实测的 MiniMax 429 原文
QUOTA_429 = ("Error code: 429 - {'type': 'error', 'error': {'type': 'rate_limit_error', 'message': "
             "'已达到 Token Plan 用量上限：请升级 Token Plan 套餐或购买积分补充用量。 (2056)'}}")

# 2026-12-04 实测的 MiniMax 400 原文（当时试了 thinking.type="disabled"）
BAD_REQUEST_400 = ("Error code: 400 - {'type': 'error', 'error': {'type': 'invalid_request_error', 'message': "
                   "'invalid params, model \"MiniMax-M4\" requires adaptive thinking; thinking.type=\"disabled\" "
                   "(including reasoning.effort=none) is not allowed (2013)'}}")


class _Block:
    def __init__(self, type_, text=""):
        self.type = type_
        self.text = text


class _Details:
    def __init__(self, thinking_tokens):
        self.thinking_tokens = thinking_tokens


class _Usage:
    def __init__(self, input_tokens, output_tokens, thinking_tokens):
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.cache_read_input_tokens = 0
        self.output_tokens_details = _Details(thinking_tokens)


class _Message:
    """和真 SDK 的 Message 用到的属性一致：content / stop_reason / usage。"""

    def __init__(self, raw):
        self.id = "fake"
        self.content = [_Block("thinking"), _Block("text", raw)]
        self.stop_reason = "end_turn"
        self.usage = _Usage(49 + 2176, 1500 + len(raw) // 2, 1000)

    def model_dump(self):
        return {"stop_reason": self.stop_reason, "content": [{"type": b.type, "text": b.text} for b in self.content]}


def recording_for(url: str):
    path = FIX_LLM / (hashlib.sha1(url.encode("utf-8")).hexdigest()[:16] + ".json")
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


class _Messages:
    def create(self, model, max_tokens, messages, **kw):
        prompt = messages[0]["content"]
        m = _URL_RE.search(prompt)
        url = m.group(1) if m else ""
        t = _TITLE_RE.search(prompt)
        title = t.group(1) if t else ""
        p = _PART_RE.search(prompt)
        part = int(p.group(1)) if p else 1
        mode = os.environ.get("FAKE_ANTHROPIC_MODE", "recorded")
        time.sleep(float(os.environ.get("FAKE_ANTHROPIC_SLEEP", "0") or 0))

        raw, result = None, "ok"
        rec = recording_for(url) if url else None
        if rec is not None:
            chunks = rec.get("chunks") or []
            raw = chunks[part - 1].get("raw") if part <= len(chunks) else None
        if mode == "allfail":
            raise RuntimeError("Connection error.")
        if mode == "quota":
            result = "quota"
        elif mode == "fail-unrecorded" and raw is None:
            result = "bad_request"
        elif raw is None:
            raw = json.dumps({"kind": "news", "article_summary": f"（测试替身：{title or url} 没有真实录制响应）",
                              "releases": []}, ensure_ascii=False)
            result = "generic"
        with open(os.environ.get("FAKE_ANTHROPIC_LOG", "/tmp/fake_anthropic_calls.log"), "a", encoding="utf-8") as f:
            f.write(json.dumps({"url": url, "max_tokens": max_tokens, "part": part, "result": result},
                               ensure_ascii=False) + "\n")
        if result == "quota":
            raise RuntimeError(QUOTA_429)
        if result == "bad_request":
            raise RuntimeError(BAD_REQUEST_400)
        return _Message(raw)


class Anthropic:
    def __init__(self, api_key=None, base_url=None, timeout=None, **kw):
        self.messages = _Messages()
