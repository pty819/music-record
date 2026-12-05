"""provider_failover 的输出预算 / 熔断状态机。不联网：底层调用换成脚本化的假实现，
数字和报错文本取自 2026-12-04 的真实接口返回（见 tests/fixtures/llm/839fd642fc95b09a.json 的 note）。

真实事故：MiniMax-M4 是推理模型且不允许关思考，年度合集那篇的思考吃光了 8192 的输出预算，
正文为空（stop_reason=max_tokens, thinking_tokens=8192, 104.5s）；旧代码拿到空串就静默当失败。
"""
import json

import pytest

import provider_failover as pf

QUOTA_429 = ("Error code: 429 - {'type': 'error', 'error': {'type': 'rate_limit_error', 'message': "
             "'已达到 Token Plan 用量上限：请升级 Token Plan 套餐或购买积分补充用量。 (2056)'}}")


@pytest.fixture
def one_provider(monkeypatch):
    """只留一个假 provider，并复位熔断状态；假实现按需写入真实的用量数字。"""
    monkeypatch.setattr(pf, "PROVIDERS", [{"name": "minimax", "label": "MiniMax-M4", "key": "k", "enabled": True}])
    monkeypatch.setattr(pf, "_active_provider", 0)
    monkeypatch.setattr(pf, "_error_log", [])
    monkeypatch.setattr(pf, "_usage", {"calls": 0, "input_tokens": 0, "output_tokens": 0, "thinking_tokens": 0,
                                       "seconds": 0.0, "budget_retries": 0})
    monkeypatch.setattr(pf.time, "sleep", lambda s: None)
    monkeypatch.setattr(pf, "_quota_cooldown", {})
    monkeypatch.setattr(pf, "_quota_error", {})
    return pf


def real_usage(output, thinking):
    """写入一次真实调用的用量数字（input 取实验里 49 + cache_read 2176）。"""
    pf._set_meta(input=2225, output=output, thinking=thinking)


def test_budget_is_escalated_when_thinking_eats_the_output(one_provider, monkeypatch, capsys):
    """第一次：8192 全是思考、正文为空（真实数字）→ 不占重试次数，预算 ×4 再调一次。"""
    budgets = []

    def fake_call(p, prompt, max_tokens, temperature):
        budgets.append(max_tokens)
        if max_tokens == 8192:
            real_usage(8192, 8192)
            raise pf.BudgetExhausted("输出预算用尽（max_tokens=8192 thinking_tokens=8192 正文 0 字符）", "")
        real_usage(18762, 16692)
        return '{"kind": "multi_review", "releases": []}'
    monkeypatch.setattr(one_provider, "_call", fake_call)
    assert one_provider.call_text_with_failover("x") == ('{"kind": "multi_review", "releases": []}', "minimax", "")
    assert budgets == [8192, 32768]
    assert "输出预算 ↑ 32768" in capsys.readouterr().err          # 加预算必须留痕
    usage = one_provider.get_usage()
    assert (usage["calls"], usage["budget_retries"]) == (2, 1)
    assert (usage["input_tokens"], usage["output_tokens"], usage["thinking_tokens"]) == (4450, 26954, 24884)


def test_truncated_output_at_the_cap_is_returned_with_a_note(one_provider, monkeypatch, capsys):
    """到上限还被截断：返回残缺正文 + note="truncated"，由 rec_llm 打捞，并明说。"""
    budgets = []

    def fake_call(p, prompt, max_tokens, temperature):
        budgets.append(max_tokens)
        real_usage(32768, 20000)
        raise pf.BudgetExhausted("输出预算用尽", '{"kind": "multi_review", "releases": [{"artist": "Rone"}' if max_tokens > 8192 else "")
    monkeypatch.setattr(one_provider, "_call", fake_call)
    text, provider, note = one_provider.call_text_with_failover("x")
    assert (text, provider, note) == ('{"kind": "multi_review", "releases": [{"artist": "Rone"}', "minimax", "truncated")
    assert budgets == [8192, 32768] and len(one_provider.get_error_log()) == 2
    assert "已到预算上限" in capsys.readouterr().err


def test_empty_body_is_an_error_with_a_reason(one_provider, monkeypatch):
    """接口 200 但没有 text 块：必须带着原因报出来，不能静默返回 None。"""
    monkeypatch.setattr(one_provider, "RETRIES", 0)

    def fake_call(p, prompt, max_tokens, temperature):
        raise RuntimeError("MiniMax-M4 返回空正文（stop_reason=end_turn）")
    # 用 monkeypatch 而不是直接赋值：直接改模块属性不会还原，会污染后面走真实 _call 的用例
    monkeypatch.setattr(one_provider, "_call", fake_call)
    assert one_provider.call_text_with_failover("x") == (None, "all-failed", "MiniMax-M4 返回空正文（stop_reason=end_turn）")
    assert "返回空正文" in one_provider.get_error_log()[-1]


def test_quota_error_switches_provider_without_retry(monkeypatch):
    """真实 429（Token Plan 上限）：不重试，立刻切到备用 provider。"""
    monkeypatch.setattr(pf, "PROVIDERS", [
        {"name": "minimax", "label": "MiniMax-M4", "key": "k", "enabled": True},
        {"name": "glm", "label": "GLM-5.3-Flash", "key": "g", "enabled": True}])
    monkeypatch.setattr(pf, "_active_provider", 0)
    monkeypatch.setattr(pf, "_error_log", [])
    monkeypatch.setattr(pf, "_quota_cooldown", {})
    monkeypatch.setattr(pf, "_quota_error", {})
    seen = []

    def fake_call(p, prompt, max_tokens, temperature):
        seen.append(p["name"])
        if p["name"] == "minimax":
            raise RuntimeError(QUOTA_429)
        return "备用 provider 的输出"
    monkeypatch.setattr(pf, "_call", fake_call)
    assert pf.call_text_with_failover("x") == ("备用 provider 的输出", "glm", "")
    assert seen == ["minimax", "glm"]
    assert pf.active_provider()["name"] == "glm"                      # 熔断状态留在备用上，后续调用不再撞主


def test_http_error_carries_the_response_body(monkeypatch):
    """2026-10-09 的教训：裸 HTTPError 的 str() 只有 "HTTP Error 400: Bad Request"，看不到响应体
    （Ark 订阅过期的原因 InvalidSubscription 就在 body 里），故障因此潜伏了六天。响应体必须进异常文本。"""
    import io
    import urllib.error
    import urllib.request

    monkeypatch.setattr(pf, "PROVIDERS", [{"name": "glm", "label": "GLM-5.3-Flash", "key": "g", "enabled": True,
                                            "api_mode": "openai", "base_url": "https://example.invalid/v4",
                                            "model": "glm-5.3-flash"}])
    monkeypatch.setattr(pf, "_active_provider", 0)
    monkeypatch.setattr(pf, "_error_log", [])
    monkeypatch.setattr(pf, "RETRIES", 0)
    monkeypatch.setattr(pf.time, "sleep", lambda s: None)

    def raise_400(req, timeout=None):
        body = json.dumps({"error": {"code": "InvalidSubscription",
                                     "message": "does not have a valid CodingPlan subscription"}}).encode()
        raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {}, io.BytesIO(body))

    monkeypatch.setattr(urllib.request, "urlopen", raise_400)
    text, provider, note = pf.call_text_with_failover("x")
    assert (text, provider) == (None, "all-failed")
    assert "HTTP 400 Bad Request" in note and "InvalidSubscription" in note
    assert "InvalidSubscription" in pf.get_error_log()[-1]


def _two_providers(monkeypatch):
    monkeypatch.setattr(pf, "PROVIDERS", [
        {"name": "minimax", "label": "MiniMax-M4", "key": "k", "enabled": True},
        {"name": "glm", "label": "GLM-5.3-Flash", "key": "g", "enabled": True}])
    monkeypatch.setattr(pf, "_active_provider", 0)
    monkeypatch.setattr(pf, "_error_log", [])
    monkeypatch.setattr(pf, "_quota_cooldown", {})
    monkeypatch.setattr(pf, "_quota_error", {})
    monkeypatch.setattr(pf, "_fallback_calls", 0)
    monkeypatch.setattr(pf, "_provider_stats", {p["name"]: {"ok": 0, "fail": 0} for p in pf.PROVIDERS})
    monkeypatch.setattr(pf.time, "sleep", lambda s: None)
    seen = []

    def fake_call(p, prompt, max_tokens, temperature):
        seen.append(p["name"])
        if p["name"] == "minimax":
            raise RuntimeError(QUOTA_429)              # 主模型：Token Plan 封顶（2026-12-04 的真实情形）
        return '{"kind": "news", "releases": []}'

    monkeypatch.setattr(pf, "_call", fake_call)
    return seen


def test_fallback_is_capped_per_run(monkeypatch):
    """主模型被封顶的一整天不能整个挪到兜底上：兜底花的是用户另一套按周计额度的套餐
    （2026-12-04 实测 GLM Coding Plan 周额度已用 63%）。到上限后剩下的调用明确失败，并写明是限量。"""
    seen = _two_providers(monkeypatch)
    monkeypatch.setattr(pf, "FALLBACK_MAX_CALLS", 2)
    assert pf.call_text_with_failover("a") == ('{"kind": "news", "releases": []}', "glm", "")
    assert pf.call_text_with_failover("b") == ('{"kind": "news", "releases": []}', "glm", "")
    text, provider, note = pf.call_text_with_failover("c")
    assert (text, provider) == (None, "all-failed")
    assert "兜底 GLM-5.3-Flash 本次运行的调用上限（2）已到" in note and "用量上限" in note   # 主模型的原因也在
    assert seen.count("glm") == 2                                    # 第 3 次没有再打兜底
    assert pf.get_usage()["fallback_calls"] == 2


def test_zero_means_no_fallback_at_all(monkeypatch):
    seen = _two_providers(monkeypatch)
    monkeypatch.setattr(pf, "FALLBACK_MAX_CALLS", 0)
    assert pf.call_text_with_failover("x")[0] is None and "glm" not in seen


def test_quota_error_puts_the_provider_on_cooldown(monkeypatch):
    """报过 Token Plan 封顶的 provider 10 分钟内不再打：一天几百篇文章一篇打一次 429 既没意义也是在硬撞。
    冷却期里的失败原因要带上当初那条 429 原文；冷却到了会再探一次（主模型中途恢复就能接着用）。"""
    seen = _two_providers(monkeypatch)
    monkeypatch.setattr(pf, "PROVIDERS", [pf.PROVIDERS[0]])          # 没有兜底：只看主模型的行为
    monkeypatch.setattr(pf, "_provider_stats", {"minimax": {"ok": 0, "fail": 0}})
    first = pf.call_text_with_failover("a")
    second = pf.call_text_with_failover("b")
    assert seen == ["minimax"] and first[0] is None and second[0] is None
    assert "已达到 Token Plan 用量上限" in second[2] and "10 分钟内不再重试，到点自动再探" in second[2]
    assert pf._quota_cooldown["minimax"] > pf.time.time()
    pf._quota_cooldown["minimax"] = 0.0                              # 冷却到期
    assert pf.call_text_with_failover("c")[0] is None and seen == ["minimax", "minimax"]


def test_client_errors_are_not_retried(one_provider, monkeypatch):
    """4xx 重发不会变好：不重试、不冷却，直接换下一个 provider。
    2026-10-09 Ark 订阅过期（400 InvalidSubscription）就是每篇重试 2 次再切换，白等还刷屏。
    错误文本是 2026-12-04 实测的 MiniMax 400 原文。"""
    seen = []
    monkeypatch.setattr(one_provider, "RETRIES", 2)

    def fake_call(p, prompt, max_tokens, temperature):
        seen.append(p["name"])
        raise RuntimeError("Error code: 400 - {'type': 'error', 'error': {'type': 'invalid_request_error', "
                           "'message': 'invalid params, model \"MiniMax-M4\" requires adaptive thinking; "
                           "thinking.type=\"disabled\" (including reasoning.effort=none) is not allowed (2013)'}}")
    monkeypatch.setattr(one_provider, "_call", fake_call)
    text, provider, note = one_provider.call_text_with_failover("x")
    assert (text, provider) == (None, "all-failed") and "(2013)" in note
    assert seen == ["minimax"]                                       # 只打了一次：没有重试
    assert one_provider._quota_cooldown == {}                        # 也不是配额问题：不冷却


def test_production_config_is_m31_flash_with_medium_effort():
    """2026-12-06 用户决定：这个 skill 不用 MiniMax-M4，改回 M3.1-Flash（M4 随便跑跑就把 Token Plan 用完）。
    实测 M3.1-Flash 默认自适应思考在 v2 的抽取任务上一样重（合集一篇 39,608 输出 token），
    所以必须带着 output_config.effort=medium。改型号或改强度都要先实测，再改这里。"""
    primary = pf.PROVIDERS[0]
    assert (primary["model"], primary["api_mode"], primary["enabled"]) == ("MiniMax-M3.1-Flash", "anthropic", True)
    assert pf.REASONING_PARAMS == {"output_config": {"effort": "medium"}}


def test_anthropic_call_actually_sends_the_effort_parameter(monkeypatch):
    """effort 必须真的进了请求：接口对不认识的参数不报错，漏传了不会有任何提示，只是 token 悄悄翻几倍。"""
    import sys
    import types

    seen = {}

    class _Messages:
        def create(self, **kw):
            seen.update(kw)
            return types.SimpleNamespace(
                content=[types.SimpleNamespace(type="text", text="OK")], stop_reason="end_turn", usage=None)

    class _Client:
        def __init__(self, **kw):
            self.messages = _Messages()

    fake = types.ModuleType("anthropic")
    fake.Anthropic = _Client
    monkeypatch.setitem(sys.modules, "anthropic", fake)
    assert pf._call_anthropic(pf.PROVIDERS[0], "回复 OK", 2048, 0.3) == "OK"
    assert seen["model"] == "MiniMax-M3.1-Flash"
    assert seen["output_config"] == {"effort": "medium"}
    assert seen["max_tokens"] == 2048 and "thinking" not in seen       # 不传 thinking：两个模型都不允许关

