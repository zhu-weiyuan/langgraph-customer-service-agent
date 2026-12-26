from types import SimpleNamespace

from agent.llm_gateway import LLMGateway


def _model(**kw):
    base = {"protocol": "openai_chat_completions", "provider": "openai-compatible", "model_id": "m"}
    base.update(kw)
    return SimpleNamespace(**base)


def test_provider_payload_passes_reasoning_effort_from_env(monkeypatch):
    monkeypatch.setenv("LLM_REASONING_EFFORT", "none")
    payload = LLMGateway._provider_payload(_model(), [{"role": "user", "content": "hi"}], 0.1, 512)
    assert payload["reasoning_effort"] == "none"


def test_provider_payload_omits_reasoning_effort_when_unset(monkeypatch):
    monkeypatch.delenv("LLM_REASONING_EFFORT", raising=False)
    payload = LLMGateway._provider_payload(_model(), [{"role": "user", "content": "hi"}], 0.1, 512)
    assert "reasoning_effort" not in payload


def test_provider_payload_does_not_pass_reasoning_effort_to_local(monkeypatch):
    monkeypatch.setenv("LLM_REASONING_EFFORT", "none")
    payload = LLMGateway._provider_payload(
        _model(provider="llamacpp"), [{"role": "user", "content": "hi"}], 0.1, 512)
    assert "reasoning_effort" not in payload
    assert payload["chat_template_kwargs"] == {"enable_thinking": False}
