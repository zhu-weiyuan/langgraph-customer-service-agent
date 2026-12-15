from langchain_core.messages import AIMessage, HumanMessage

from agent import nodes


def test_nodes_estimate_tokens_delegates_to_shared_estimator(monkeypatch):
    monkeypatch.setattr(nodes, "_unified_estimate_tokens", lambda text: 37 if text == "统一" else 0)
    assert nodes.estimate_tokens("统一") == 37


def test_nodes_request_budget_includes_shared_message_overhead(monkeypatch):
    monkeypatch.setattr(nodes, "_unified_estimate_tokens", lambda text: len(str(text)))
    monkeypatch.setattr(nodes, "_estimate_messages_tokens", lambda messages: 10 * len(list(messages)))
    budget = nodes.estimate_total_tokens(
        [HumanMessage(content="你好"), AIMessage(content="您好")], "系统",
    )
    assert budget == {
        "system_tokens": 2,
        "messages_tokens": 20,
        "total": 22,
        "within_budget": True,
        "remaining_for_output": nodes.MAX_INPUT_TOKENS - 22 - nodes.RESERVED_OUTPUT_TOKENS,
    }


def test_nodes_trim_uses_the_same_message_estimator(monkeypatch):
    seen = []

    def fake_estimate(messages):
        materialized = list(messages)
        seen.append(len(materialized))
        return len(materialized) * 10

    monkeypatch.setattr(nodes, "_estimate_messages_tokens", fake_estimate)
    messages = [HumanMessage(content=str(index)) for index in range(4)]
    trimmed = nodes._trim_messages_by_tokens(messages, max_tokens=20)
    assert [message.content for message in trimmed] == ["2", "3"]
    assert seen[0] == 4
    assert seen[-1] == 1
