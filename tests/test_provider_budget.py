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
