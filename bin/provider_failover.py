#!/usr/bin/env python3
"""
provider_failover.py — 多 LLM provider 容错层，供 rec_llm.py 使用。

设计目标：抽取 / 评分不单点依赖 MiniMax。主 provider 在 Token Plan 配额耗尽 / 429 /
持续失败时，自动切到 PROVIDERS 里配置的备用 provider，保证每日推荐不中断。

⚠️ 这个文件的母版是仓库 bin/（生产 cron 跑的就是它）。安装版 skill 的 scripts/ 只是
镜像，会被 sync_skill_to_repo.py 用仓库版覆盖回去——改模型只改装训版等于没改
（2026-12-04 实测踩过：改装训版两小时后被同步覆盖回旧模型）。

对外只有一个函数：
    call_text_with_failover(prompt) -> (text | None, provider_name, note)
    note 是给人看的原因："" 正常；"truncated" 输出到预算上限仍被截断（text 是残缺正文）；
    全部 provider 失败时返回 (None, "all-failed", 最后的错误)。JSON 的解析与校验在 rec_llm.py 里做。

provider 定义：
  1. MiniMax-M3.1-Flash（Anthropic 兼容端点，api.minimaxi.com/anthropic），
     带 output_config.effort="medium"（见下面"思考强度"）
  2. GLM-5.3-Flash（z.ai Coding Plan，OpenAI 兼容）—— MiniMax 429 时兜底，但每次运行限量
     （FALLBACK_MAX_CALLS，见下）：兜底花的是用户另一套按周计额度的套餐，不能整天地挪过去。
     ⚠️ 旧备 provider 火山 Ark CodingPlan 已于 2026-10-09 删除：订阅过期返回
     InvalidSubscription / HTTP 400，连续六天 0 次成功。新增 provider 往 PROVIDERS 追加即可。

思考强度（2026-12-06 实测，MiniMax-M3.1-Flash）：
  MiniMax 的 M4 和 M3.1-Flash 都是推理模型，而且都不允许关思考
  （thinking.type="disabled" → HTTP 400 "model requires adaptive thinking"(2013)）。
  默认的自适应思考在 v2 的抽取任务上非常重：一篇 9 张发行的合集，M3.1-Flash 默认要
  39,608 个输出 token（思考 37,200）、226 秒——Token Plan 很快就触顶（M4 同样，12-04 / 12-05 都是）。
  实测唯一有效的旋钮是 Anthropic 的 output_config={"effort": ...}（REASONING_PARAMS）：
                      合集（9 张，2 块）        新闻（1 块）
    默认 adaptive      39,608 输出 / 226 秒      5,023 输出 / 37 秒
    effort=low          2,465 输出 /  18 秒      1,135 输出 / 11 秒    简评偶尔短于 150 字
    effort=medium       5,507 输出 /  34 秒      1,287 输出 / 15 秒    12 篇对照：名单 9 篇一致、没有变少
  reasoning_effort / reasoning.effort / thinking.budget_tokens 这几种写法接口不报错，但也不理会。
  ⚠️ 接口对漏传的参数同样不报错：REASONING_PARAMS 丢了不会有任何提示，只是 token 悄悄翻几倍。
  tests/test_provider_budget.py 盯着这一点。

输出预算：首次用 MAX_TOKENS；stop_reason=max_tokens 时预算 × TOKEN_BUDGET_STEP 重试
  （不占重试次数），到 TOKEN_BUDGET_MAX 仍被截断才返回残缺正文 + note="truncated"，
  由 rec_llm.parse_response 打捞已完整的部分。
  ⚠️ 预算加倍是从头再想一遍，第一次的思考 token 是白烧的（默认自适应下一篇合集白烧 2 × 8192）。
  带上 effort=medium 之后一般一次就够；这个机制留着兜底。

使用：Python 侧直接 import；命令行无参数运行做连通性自检。
"""
import json
import os
import re
import sys
import threading
import time
from pathlib import Path

# ── provider 配置 ──────────────────────────────────────────

_ENV_PATH = Path.home() / ".hermes" / ".env"


def _read_env_key(var_name):
    """从 ~/.hermes/.env 读取单个 key（带引号 / 不带引号都支持）。"""
    if not _ENV_PATH.exists():
        return ""
    for line in _ENV_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith(f"{var_name}="):
            return line.split("=", 1)[1].strip().strip("'\"")
    return ""


def _minimax_key():
    """MiniMax key 优先级：文件 > 环境变量 > .env。"""
    key_path = Path("/home/liyifan/.config/music-recs/minimax_cn_key")
    if key_path.exists():
        k = key_path.read_text(encoding="utf-8").strip()
        if k:
            return k
    return os.environ.get("MINIMAX_CN_API_KEY", "") or _read_env_key("MINIMAX_CN_API_KEY")


def _glm_key():
    """GLM (z.ai Coding Plan) key，从 ~/.hermes/.env 读取。"""
    return os.environ.get("GLM_API_KEY", "") or _read_env_key("GLM_API_KEY")


def _glm_base_url():
    return (
        os.environ.get("GLM_BASE_URL", "")
        or _read_env_key("GLM_BASE_URL")
        or "https://api.z.ai/api/coding/paas/v4"
    )


PROVIDERS = [
    {
        "name": "minimax",
        "label": "MiniMax-M3.1-Flash",
        "api_mode": "anthropic",
        "base_url": "https://api.minimaxi.com/anthropic",
        # 2026-12-06：从 MiniMax-M4 改回 MiniMax-M3.1-Flash（用户决定：M4 随便跑跑就把
        # Token Plan 用完）。只改这个 skill——hermes 网关和 OpenViking 的 M4 不在这次范围内。
        # model id 是 v1（2026-10-19 起）用的正式名；2026-12-06 在 /anthropic 端点真调 200。
        # 实测 M3.1-Flash 在默认自适应思考下和 M4 一样重，所以必须同时带 REASONING_PARAMS
        # （output_config.effort=medium，见文件头"思考强度"）。
        # 注意它是推理模型：响应 content 数组会先出现 thinking 块再是 text 块，
        # 思考 token 计入 max_tokens。
        "model": "MiniMax-M3.1-Flash",
        "key": _minimax_key(),
        "enabled": True,
    },
    # 2026-10-18 加入：MiniMax Token Plan 用量上限（429）时兜底。
    # z.ai Coding Plan OpenAI 兼容端点，reasoning 模型，最终答案在 content。
    # model id 来自 z.ai /models 接口实测（2026-10-18）：列表里有
    # glm-5.3 / glm-5.3-flash / glm-5.3-flashx，只有 flash 套餐内可调——
    # flashx 返回 1311 "subscription plan does not yet include"。
    # MUSIC_RECORD_ROOT 是测试沙箱标记：沙箱里禁用真实备用 provider，保证
    # 测试的「不联网、全挂 / 全成」语义不被真网络调用破坏。
    {
        "name": "glm",
        "label": "GLM-5.3-Flash",
        "api_mode": "openai",
        "base_url": _glm_base_url(),
        "model": "glm-5.3-flash",
        "key": _glm_key(),
        "enabled": not os.environ.get("MUSIC_RECORD_ROOT"),
    },
]

MAX_TOKENS = 8192         # 首次调用的输出预算（含思考）
TOKEN_BUDGET_STEP = 4     # 预算用尽时乘以它重试
TOKEN_BUDGET_MAX = 32768  # 预算上限；到顶仍被截断就用残缺正文
TIMEOUT = 600             # 推理模型思考慢：实测一篇合集 210s；预算加到 32768 后还要更长
RETRIES = 2  # 每个 provider 内重试次数（熔断后换 provider 也算一次整体重试）

# 传给 anthropic 端点的额外参数。实测只有 output_config.effort 能调低 MiniMax 的思考量
# （thinking.type="disabled" M4 和 M3.1-Flash 都拒绝；budget_tokens 被无视）。见文件头"思考强度"。
REASONING_PARAMS: dict = {"output_config": {"effort": "medium"}}

# 兜底 provider（PROVIDERS[1:]）每次运行的调用上限。
# 兜底走的是用户的另一套套餐（GLM Coding Plan：Pro 档，按周计额度——2026-12-04 实测周额度已用 63%）。
# 主模型被 Token Plan 封顶（429/2056，要充值才恢复）时，如果不限量，一天的几百次调用会整个挪到
# 兜底上，等于悄悄吃掉用户另一套套餐。所以默认封顶：到顶后剩下的文章记为失败、不 push 残缺报告，
# 等主模型配额恢复后重试。0 = 完全不用兜底；想放开就设大一点。
# 2026-12-04 实测参考：GLM-5.3-Flash 每次调用输入约 2k / 输出约 4.8k token（其中思考约 3.8k）。
FALLBACK_MAX_CALLS = int(os.environ.get("MUSIC_RECORD_FALLBACK_MAX_CALLS", "60"))
_fallback_calls = 0            # 本次运行（进程内）已经打到兜底 provider 上的调用数
_fallback_lock = threading.Lock()

# 一个 provider 报了配额封顶（429 / Token Plan 上限）之后，这么多秒内不再打它。
# 配额窗口不会秒级恢复；主模型封顶的一天里，一天几百篇文章一篇打一次 429 既没意义，也是在硬撞。
# 到点后下一次调用会再探一次——主模型中途恢复就能接着用。
QUOTA_RECHECK_S = 600
_quota_cooldown: dict[str, float] = {}   # provider name → 冷却到什么时候
_quota_error: dict[str, str] = {}        # provider name → 当初那条错误原文（冷却期里的失败原因要带上它）

# OpenAI 兼容端点全局最小调用间隔（z.ai Coding Plan 对 RPM 敏感，实测 2s 串行全过）
_OPENAI_MIN_INTERVAL_S = 2.0
_openai_lock = threading.Lock()
_last_openai_ts = 0.0

# 熔断状态（进程内共享）
_active_provider = 0
_provider_stats = {p["name"]: {"ok": 0, "fail": 0} for p in PROVIDERS}
_switch_log = []
_error_log: list[str] = []   # 最近 100 条失败原因，给管线的报告脚注用
# 最近一次底层调用返回的 token 用量。抽取是多线程跑的，所以必须是 thread-local：
# 共享的话 A 线程的用量会被 B 线程的调用覆盖，统计会串。
_last_meta = threading.local()
_usage = {"calls": 0, "input_tokens": 0, "output_tokens": 0, "thinking_tokens": 0,
          "seconds": 0.0, "budget_retries": 0}


class BudgetExhausted(Exception):
    """输出预算用尽（anthropic: stop_reason=max_tokens；openai: finish_reason=length）。
    text 是残缺正文，可能为空。"""

    def __init__(self, msg, text=""):
        super().__init__(msg)
        self.text = text


def _set_meta(**kw) -> None:
    _last_meta.input = int(kw.get("input") or 0)
    _last_meta.output = int(kw.get("output") or 0)
    _last_meta.thinking = int(kw.get("thinking") or 0)


def _note_usage(elapsed: float) -> None:
    """累计 token 用量。Token Plan 和 hermes 网关共用，这个数要进报告脚注。"""
    _usage["calls"] += 1
    _usage["seconds"] += elapsed
    _usage["input_tokens"] += getattr(_last_meta, "input", 0)
    _usage["output_tokens"] += getattr(_last_meta, "output", 0)
    _usage["thinking_tokens"] += getattr(_last_meta, "thinking", 0)


def get_usage() -> dict:
    return {**_usage, "fallback_calls": _fallback_calls}


def reset_usage() -> None:
    global _fallback_calls
    for k in _usage:
        _usage[k] = 0.0 if k == "seconds" else 0
    _fallback_calls = 0


def fallback_capped() -> bool:
    """兜底 provider 本次运行的调用额度（FALLBACK_MAX_CALLS）是否已用完。"""
    return _fallback_calls >= FALLBACK_MAX_CALLS


# ── 底层调用 ───────────────────────────────────────────────


def _call_anthropic(provider, prompt_text, max_tokens, temperature):
    """Anthropic 兼容端点（MiniMax）。

    ⚠️ 不传 temperature：anthropic SDK ≥1.0 已把该参数移出 messages.create 的签名，
    传了直接 TypeError: unexpected keyword argument 'temperature'，全量失败。
    """
    import anthropic

    client = anthropic.Anthropic(
        api_key=provider["key"],
        base_url=provider["base_url"],
        timeout=TIMEOUT,
    )
    message = client.messages.create(
        model=provider["model"],
        max_tokens=max_tokens,
        messages=[{"role": "user", "content": prompt_text}],
        **REASONING_PARAMS,
    )
    u = getattr(message, "usage", None)
    _set_meta(
        input=getattr(u, "input_tokens", 0) or 0,
        output=getattr(u, "output_tokens", 0) or 0,
        thinking=getattr(getattr(u, "output_tokens_details", None), "thinking_tokens", 0) or 0,
    )
    # 推理模型的 content 是 [thinking, text, …]：只取 text 块，全部拼起来
    text = "\n".join(
        b.text for b in message.content if getattr(b, "type", "") == "text" and getattr(b, "text", None)
    ).strip()
    stop = getattr(message, "stop_reason", None)
    if stop == "max_tokens":
        raise BudgetExhausted(
            f"输出预算用尽（max_tokens={max_tokens} thinking_tokens={_last_meta.thinking} 正文 {len(text)} 字符）", text)
    if not text:
        raise RuntimeError(f"返回空正文（stop_reason={stop}）")
    return text


def _call_openai(provider, prompt_text, max_tokens, temperature):
    """OpenAI 兼容端点（z.ai GLM）。全局节流，防止触发 Coding Plan RPM 限制。"""
    global _last_openai_ts
    with _openai_lock:
        wait = _last_openai_ts + _OPENAI_MIN_INTERVAL_S - time.time()
        if wait > 0:
            time.sleep(wait)
        _last_openai_ts = time.time()

    import urllib.error
    import urllib.request

    payload = json.dumps({
        "model": provider["model"],
        "max_tokens": max_tokens,
        "temperature": temperature,
        "messages": [{"role": "user", "content": prompt_text}],
    }).encode("utf-8")

    req = urllib.request.Request(
        f"{provider['base_url']}/chat/completions",
        data=payload,
        headers={
            "Authorization": f"Bearer {provider['key']}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        # HTTPError 的 str() 只有 "HTTP Error 400: Bad Request"，看不到响应体 —— 2026-10-09 Ark 订阅
        # 过期的原因（InvalidSubscription）就在 body 里，却因此潜伏了六天。把 body 带进异常文本。
        try:
            detail = e.read().decode("utf-8", "replace")[:400]
        except Exception:
            detail = ""
        raise RuntimeError(f"HTTP {e.code} {e.reason}: {detail}") from None
    try:
        body = json.loads(raw)
    except ValueError:
        raise RuntimeError(f"响应不是 JSON: {raw[:200]}") from None
    # 提取 content（reasoning 模型的思考在 reasoning_content 里，不取）
    choice = body["choices"][0]
    usage = body.get("usage") or {}
    _set_meta(
        input=usage.get("prompt_tokens") or 0,
        output=usage.get("completion_tokens") or 0,
        thinking=(usage.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0,
    )
    content = (choice["message"].get("content") or "").strip()
    if choice.get("finish_reason") == "length":
        raise BudgetExhausted(f"输出预算用尽（max_tokens={max_tokens} finish_reason=length 正文 {len(content)} 字符）", content)
    if not content:
        raise RuntimeError(f"返回空正文（finish_reason={choice.get('finish_reason')}）")
    return content


def _call(provider, prompt_text, max_tokens, temperature):
    if provider["api_mode"] == "anthropic":
        return _call_anthropic(provider, prompt_text, max_tokens, temperature)
    return _call_openai(provider, prompt_text, max_tokens, temperature)


def _is_quota_error(err_str):
    """判断是否是配额耗尽类错误（应切换 provider 而非重试）。"""
    quota_signals = (
        "2056", "用量上限", "quota", "Token Plan", "rate limit",
        "429", "too many requests", "insufficient",
    )
    return any(s in str(err_str).lower() for s in quota_signals)


def _is_permanent_error(err_str):
    """4xx 客户端错误：同样的请求重发不会变好（参数非法 / 鉴权 / 订阅 / 模型不存在 / 请求过大）。
    不重试，直接换下一个 provider；也不进冷却——它不是配额问题，下一篇可能就好了。
    2026-10-09 Ark 订阅过期（400 InvalidSubscription）每篇都重试 2 次再切换，白等还刷屏。"""
    m = re.search(r"(?:Error code: |HTTP )(\d{3})\b", str(err_str))
    return bool(m) and m.group(1) in ("400", "401", "403", "404", "413", "422")


def _record_error(label, err):
    _error_log.append(f"{time.strftime('%H:%M:%S')} {label}: {err}")
    del _error_log[:-100]


# ── 对外 API ───────────────────────────────────────────────


def active_provider():
    return PROVIDERS[_active_provider]


def get_stats():
    return dict(_provider_stats)


def get_switch_log():
    return list(_switch_log)


def get_error_log():
    return list(_error_log)


def switch_provider(reason, to_idx=None):
    """切换到指定 provider（默认下一个）。记录日志。"""
    global _active_provider
    if to_idx is None:
        to_idx = (_active_provider + 1) % len(PROVIDERS)
    _active_provider = to_idx
    ts = time.strftime("%H:%M:%S")
    _switch_log.append(f"[{ts}] 切换到 {PROVIDERS[to_idx]['label']}: {reason}")
    print(f"    ⚡ 切换 provider → {PROVIDERS[to_idx]['label']} ({reason})", file=sys.stderr)


def call_text_with_failover(prompt_text, *, max_tokens=None, temperature=0.3):
    """带熔断 / 重试 / 切换的一次文本调用。

    返回 (text | None, provider_name, note)：
      note == ""           正常
      note == "truncated"  输出到预算上限仍被截断，text 是残缺正文（调用方可打捞）
      text is None         没有 provider 接住，note 写明是谁、为什么（含兜底限量 / 配额冷却）
    配额类错误（429 / Token Plan 上限）立即切换不重试，且 QUOTA_RECHECK_S 内不再打这个 provider；
    输出预算用尽先加预算；其他错误每个 provider 内重试 RETRIES 次再切换。
    兜底 provider（PROVIDERS[1:]）每次运行最多打 FALLBACK_MAX_CALLS 次。
    """
    global _active_provider, _fallback_calls
    budget = max_tokens or MAX_TOKENS
    tried = 0
    idx = _active_provider
    partial = ""
    last_err = ""
    capped = ""
    cooling: set[str] = set()

    def skip() -> None:
        nonlocal tried, idx
        tried += 1
        idx = (idx + 1) % len(PROVIDERS)

    while tried < len(PROVIDERS):
        p = PROVIDERS[idx]
        is_fallback = idx > 0
        if not p["enabled"] or not p["key"]:
            skip()
            continue
        if is_fallback and fallback_capped():
            capped = p["label"]       # 兜底额度用完：不打网络，直接看下一个（可能是主 provider）
            skip()
            continue
        if time.time() < _quota_cooldown.get(p["name"], 0.0):
            cooling.add(p["name"])    # 刚报过配额封顶，还在冷却期
            skip()
            continue

        attempts = 0
        exhausted = False
        why = f"重试{RETRIES}次仍失败"
        while attempts <= RETRIES:
            if is_fallback and fallback_capped():   # 重试 / 加预算的过程中到了上限
                capped = p["label"]
                exhausted = True
                break
            t0 = time.time()
            if is_fallback:
                with _fallback_lock:
                    _fallback_calls += 1
            try:
                text = _call(p, prompt_text, budget, temperature)
                _note_usage(time.time() - t0)
                _provider_stats[p["name"]]["ok"] += 1
                return text, p["name"], ""
            except BudgetExhausted as e:
                _note_usage(time.time() - t0)
                last_err = str(e)
                partial = e.text or partial
                _record_error(p["label"], last_err)
                if budget < TOKEN_BUDGET_MAX:
                    budget = min(budget * TOKEN_BUDGET_STEP, TOKEN_BUDGET_MAX)
                    _usage["budget_retries"] += 1
                    print(f"    [输出预算 ↑ {budget}] {last_err}", file=sys.stderr)
                    continue                      # 加预算重试，不占重试次数
                print(f"    ⚠ {p['label']} {last_err}；已到预算上限，改用残缺输出", file=sys.stderr)
                return (partial or None), p["name"], "truncated"
            except Exception as e:  # 网络 / HTTP / SDK 错误一律走重试与切换
                last_err = str(e)
                _record_error(p["label"], last_err)
                _provider_stats[p["name"]]["fail"] += 1
                if _is_quota_error(last_err):
                    # 配额耗尽 → 立即切换，不重试；并进入冷却期
                    _quota_cooldown[p["name"]] = time.time() + QUOTA_RECHECK_S
                    # 留给冷却期里的失败原因用：去掉 request_id（每次都不一样，没有诊断价值，截断了还难看）
                    _quota_error[p["name"]] = re.sub(r",\s*'request_id':\s*'[^']*'", "", last_err)
                    switch_provider(f"配额/限流: {last_err[:80]}", to_idx=(idx + 1) % len(PROVIDERS))
                    exhausted = True
                    break
                if _is_permanent_error(last_err):
                    why = "不可重试的 4xx"
                    break
                attempts += 1
                if attempts <= RETRIES:
                    delay = 2 ** (attempts - 1)
                    print(f"    [retry {attempts}/{RETRIES} {p['label']}] {last_err[:100]}", file=sys.stderr)
                    time.sleep(delay)
        # 重试用尽或配额错误 → 切下一个 provider
        if not exhausted:
            switch_provider(f"{p['label']} {why}: {last_err[:80]}", to_idx=(idx + 1) % len(PROVIDERS))
        skip()

    # 没有一个 provider 接住：把原因拼清楚。一个都没打成网络调用（都在冷却 / 兜底到顶 / 被沙箱禁用）时
    # last_err 是空的，不能让人对着空白猜。
    parts = [last_err] if last_err else []
    for name in sorted(cooling):
        parts.append(f"{next(x['label'] for x in PROVIDERS if x['name'] == name)} 配额封顶"
                     f"（{_quota_error.get(name, '')[:300]}；{QUOTA_RECHECK_S // 60} 分钟内不再重试，到点自动再探）")
    if capped:
        # 明说兜底为什么没接住：是限量，不是兜底挂了
        parts.append(f"兜底 {capped} 本次运行的调用上限（{FALLBACK_MAX_CALLS}）已到，不继续占用它的套餐")
    return None, "all-failed", "；".join(parts) or "没有可用的 provider（缺 API key，或已被禁用）"


def self_check():
    """连通性自检：对每个 provider 做最小调用，报告可用性。

    ⚠️ key 存在 ≠ 端点可用（2026-10-09 Ark 订阅过期：`key=有 ✅ 可用` 照样打印，实际连续六天 0 次成功）。
    所以"可用"只在真实调用返回之后才下结论；失败时带完整原因（含 HTTP 响应体）。
    ⚠️ 两个都返回 OK 只证明"现在都能用"，不证明"主挂了能切走"。改 provider 配置后
    要构造一次"主挂"（真实事故：主 provider 429 且没有兜底时，整份日报归零）。
    """
    print("=== provider_failover 自检 ===")
    usable = 0
    for i, p in enumerate(PROVIDERS):
        effort = REASONING_PARAMS.get("output_config", {}).get("effort") if p["api_mode"] == "anthropic" else None
        print(f"  [{i}] {p['label']}  model={p['model']}" + (f"  effort={effort}" if effort else "")
              + f"  key={'有' if p['key'] else '无'}")
        if not p["key"]:
            print("      探测: ❌ 无 key，跳过")
            continue
        try:
            # 预算给足：推理模型的思考也算在 max_tokens 里，给小了会被误判成不可用
            text = _call(p, "回复 OK 两个字母即可", MAX_TOKENS, 0.3)
            ok = "OK" in (text or "").upper()
            usable += 1
            print(f"      探测: {'✅ 可用（返回 OK）' if ok else '⚠️ 能调通，但返回的不是 OK: ' + (text or '')[:80]}")
        except Exception as e:
            print(f"      探测: ❌ 不可用 — {str(e)[:400]}")
    print(f"\n可用 {usable}/{len(PROVIDERS)}；兜底 provider 每次运行最多 {FALLBACK_MAX_CALLS} 次调用"
          f"（MUSIC_RECORD_FALLBACK_MAX_CALLS；主 provider = {PROVIDERS[0]['label']}）\n" if len(PROVIDERS) > 1
          else f"\n可用 {usable}/{len(PROVIDERS)}\n")


if __name__ == "__main__":
    self_check()
