"""The model layer (app/ai/llm.py): any provider through LiteLLM, set in .env. LiteLLM's own mock answers stand in
for the providers: no real model is called."""

import json

import litellm
import pytest

from app.ai import agent as A
from app.ai import judge, llm
from app.core import pricing

REAL = litellm.completion  # LiteLLM's own (the tests' guard replaces it); used with mock answers only


class Recorder:
    """Stands in for litellm.completion: keeps what was sent, answers with LiteLLM's mock (tool calls or text)."""

    def __init__(self, answers):
        self.answers, self.sent, self.judged = list(answers), [], []

    def __call__(self, **kw):
        self.sent.append(json.loads(json.dumps(kw, default=str)))
        if judge.SYSTEM in json.dumps(kw["messages"][0]):  # the message's intent, read beside the chat (intent.py)
            self.judged.append(json.dumps(kw["messages"][-1]))
            answer = json.dumps({"change": True, "type_only": True})
            return REAL(model=kw["model"], messages=kw["messages"], api_key="test", mock_response=answer)
        answer = self.answers.pop(0)
        mock = {"mock_tool_calls": answer} if isinstance(answer, list) else {"mock_response": answer}
        return REAL(model=kw["model"], messages=kw["messages"], api_key="test", **mock)


def call(cid, name, **args):
    return {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


CHART_ID = {"type": "object", "properties": {"chart_id": {"type": "integer"}}, "required": ["chart_id"]}
DECL = [{"name": "get_query", "description": "Read a chart.", "parameters": CHART_ID}]


def test_a_tool_round_trip_in_the_shape_every_provider_takes(monkeypatch):
    rec = Recorder([[call("c1", "get_query", chart_id=41), call("c2", "get_query", chart_id=42)], "Done."])
    monkeypatch.setattr(llm.litellm, "completion", rec)
    history = [("user", "hi"), ("model", "yes?"), ("user", "go")]
    s = llm.LLMModel("gemini/gemini-3.5-flash-lite").start("RULES", history, DECL)
    turn = s.first()
    assert turn.calls == [
        {"name": "get_query", "args": {"chart_id": 41}},
        {"name": "get_query", "args": {"chart_id": 42}},
    ]
    first = rec.sent[0]
    assert first["model"] == "gemini/gemini-3.5-flash-lite" and first["tool_choice"] == "auto"
    assert first["tools"] == [{"type": "function", "function": DECL[0]}]
    assert [m["role"] for m in first["messages"]] == ["system", "user", "assistant", "user"]
    results = [
        {"name": "get_query", "response": {"sql": "SELECT 1"}},
        {"name": "get_query", "response": {"error": "no"}},
    ]
    out = s.send_results(results)
    assert out.text == "Done." and out.calls == []
    msgs = rec.sent[1]["messages"]
    assert msgs[-3]["role"] == "assistant" and [t["id"] for t in msgs[-3]["tool_calls"]] == ["c1", "c2"]  # as it came
    assert [(m["role"], m["tool_call_id"]) for m in msgs[-2:]] == [("tool", "c1"), ("tool", "c2")]
    assert json.loads(msgs[-2]["content"]) == {"sql": "SELECT 1"}


def test_tokens_used_are_read_for_cost_and_budgets(monkeypatch):
    monkeypatch.setattr(llm.litellm, "completion", Recorder(["hi"]))
    turn = llm.LLMModel("openai/gpt-6-luna").start("R", [("user", "hi")], []).first()
    assert turn.usage == {"input": 10, "output": 20, "cached": 0}  # LiteLLM's mock counts


def test_claude_caches_the_rules_tools_and_data(monkeypatch):
    rec = Recorder(["hi"])
    monkeypatch.setattr(llm.litellm, "completion", rec)
    llm.LLMModel("anthropic/claude-haiku-5-5").start("RULES", [("user", "hi")], DECL).first()
    system = rec.sent[0]["messages"][0]
    assert system["content"][0]["cache_control"] == {"type": "ephemeral"} and system["content"][0]["text"] == "RULES"
    rec = Recorder(["hi"])
    monkeypatch.setattr(llm.litellm, "completion", rec)
    llm.LLMModel("gemini/gemini-3.5-flash-lite").start("RULES", [("user", "hi")], DECL).first()
    assert rec.sent[0]["messages"][0]["content"] == "RULES"  # Gemini and OpenAI cache on their own


def test_unreadable_tool_arguments_go_back_to_the_model_as_an_error(monkeypatch):
    bad = {"id": "c1", "type": "function", "function": {"name": "get_query", "arguments": "{chart_id: 41"}}
    monkeypatch.setattr(llm.litellm, "completion", Recorder([[bad]]))
    turn = llm.LLMModel("gemini/x").start("R", [("user", "hi")], DECL).first()
    assert "_unreadable_arguments" in turn.calls[0]["args"]


# ---------------------------------------------------------------- settings in .env
def test_settings_new_names_old_names_and_bare_gemini_names(monkeypatch):
    monkeypatch.setenv("GEMINI_MODEL", "gemini-3.5-flash-lite")  # the settings before LiteLLM keep working
    assert llm.model_setting() == "gemini/gemini-3.5-flash-lite"
    monkeypatch.setenv("LLM_MODEL", "anthropic/claude-haiku-5-5")  # the new name wins
    monkeypatch.setenv("LLM_MODEL_STRONG", "openai/gpt-6.1-terra")
    monkeypatch.setenv("LLM_TIMEOUT", "30")
    assert llm.model_setting() == "anthropic/claude-haiku-5-5" and llm.strong_setting() == "openai/gpt-6.1-terra"
    assert llm.timeout_setting() == 30 and llm.LLMModel(llm.model_setting()).turn_seconds == 30
    monkeypatch.setenv("LLM_TIMEOUT", "soon")
    assert llm.timeout_setting() == llm.TURN_SECONDS  # a typo falls back, never crashes


def test_a_missing_key_is_said_plainly(monkeypatch):
    assert "LLM_MODEL is missing" in llm.problem()
    monkeypatch.setenv("LLM_MODEL", "anthropic/claude-haiku-5-5")
    assert llm.problem() == "ANTHROPIC_API_KEY is missing in .env (needed for anthropic/claude-haiku-5-5)."
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    assert llm.problem() is None


def test_the_chat_says_what_is_missing_instead_of_failing(svc, sales, alice, monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "openai/gpt-6-luna")
    out = svc.chat(alice, 4, "hello", A)
    assert "OPENAI_API_KEY is missing" in out["reply"]


def test_a_strong_model_without_its_key_is_skipped(monkeypatch, caplog):
    monkeypatch.setenv("LLM_MODEL", "gemini/gemini-3.5-flash-lite")
    monkeypatch.setenv("LLM_MODEL_STRONG", "anthropic/claude-sonnet-5-5")
    assert A.pick_model("build a new dashboard for sales", None) == ("gemini/gemini-3.5-flash-lite", "default")
    assert "ANTHROPIC_API_KEY is missing" in caplog.text
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    assert A.pick_model("build a new dashboard for sales", None) == ("anthropic/claude-sonnet-5-5", "strong")


def test_the_whole_chat_loop_runs_on_any_provider(svc, sales, alice, store, monkeypatch):
    """A real agent turn over the real model layer: a tool call, its result, then a proposal (mocked answers)."""
    rec = Recorder([[call("c1", "propose_change", chart_id=41, field="display", new_value="line")]])
    monkeypatch.setattr(llm.litellm, "completion", rec)
    store.add_message(alice, 4, "user", "make Monthly Revenue a line chart")
    out = A.Agent(llm.LLMModel("anthropic/claude-haiku-5-5")).handle(svc, alice, 4, "make Monthly Revenue a line chart")
    assert out["proposal"]["new"] == "line" and out["usage"]["model_calls"] == 2  # the chat call and the intent read
    assert "make Monthly Revenue a line chart" in rec.judged[0]
    assert any(st["tool"] == "judge" and st["answer"] == {"change": True, "type_only": True} for st in out["steps"])


# ---------------------------------------------------------------- cost for any provider
@pytest.mark.parametrize(
    "model, dollars",
    [
        ("gemini/gemini-3.5-flash-lite", 0.30 + 2.50),
        ("gemini-3.5-flash-lite", 0.30 + 2.50),  # traces saved before LiteLLM
        ("anthropic/claude-haiku-5-5", 0.10 + 0.50),
        ("openai/gpt-6-luna", 0.10 + 0.50),
    ],
)
def test_every_provider_is_priced(model, dollars):
    assert pricing.cost_usd(model, 1_000_000, 1_000_000, 0) == pytest.approx(dollars)


def test_a_model_we_have_no_price_for_uses_litellms_list_or_shows_unknown():
    assert pricing.cost_usd("openai/gpt-4o-mini", 1_000_000, 0, 0) == pytest.approx(0.15)  # from LiteLLM's list
    assert pricing.cost_usd("nobody/made-up-model", 1000, 1000, 0) is None
