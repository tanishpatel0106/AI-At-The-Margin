"""Offline tests for the budget roster: roster planning, generic OpenAI-compatible hosts, Gemini, quotas."""

import asyncio
from copy import deepcopy

import pytest

from aimargin.collect.planner import plan_stage
from aimargin.collect.ratelimit import is_quota_exhausted
from aimargin.collect.runner import Runner
from aimargin.providers import api_key_for, make_adapter
from aimargin.providers.base import Transport, TransportError, TransportResponse
from aimargin.providers.chat_completions import ChatCompletionsAdapter
from aimargin.providers.gemini_adapter import GeminiAdapter
from aimargin.settings import Workspace
from aimargin.store.db import Store


class RecordingTransport(Transport):
    def __init__(self, body=None, errors=()):
        self.body = body
        self.errors = list(errors)
        self.calls = []

    async def request(self, method, url, headers, json_body=None, **kwargs):
        self.calls.append((method, url, headers, json_body))
        if self.errors:
            raise self.errors.pop(0)
        return TransportResponse(200, {}, self.body, "")


def test_paper_roster_is_unchanged_and_budget_is_separate(config):
    paper = {spec.model_requested for spec in plan_stage(config, "A", 1)}
    budget = {spec.model_requested for spec in plan_stage(config, "A", 1, roster="budget")}
    assert "gpt-6-astra" in paper and "nemotron-3-ultra" not in paper
    assert {"gpt-6-luna", "claude-haiku-5-5", "deepseek-flash", "nemotron-3-ultra", "kimi-k2.6"} <= budget
    assert "gpt-6-astra" not in budget
    # Luna and Haiku join Stage C only in the budget roster.
    paper_c = {spec.model_requested for spec in plan_stage(config, "C", 1)}
    budget_c = {spec.model_requested for spec in plan_stage(config, "C", 1, roster="budget")}
    assert "gpt-6-luna" not in paper_c
    assert {"gpt-6-luna", "claude-haiku-5-5"} <= budget_c
    # Gemini's free models run in A and B; grounding is not on the free tier, so not in C yet.
    assert {"gemini-3.8-flash", "gemma-4-31b-gemini"} <= budget and "gemini-3.8-flash" not in budget_c
    with pytest.raises(ValueError, match="unknown roster"):
        plan_stage(config, "A", 1, roster="nope")


@pytest.mark.parametrize(("provider", "model_id", "api_model", "limit"), [
    ("groq", "gpt-oss-120b", "openai/gpt-oss-120b", "max_completion_tokens"),
    ("openrouter", "ernie-5.5-flash", "baidu/ernie-5.5-flash-preview:free", "max_tokens"),
    ("openrouter", "kimi-k2.6", "moonshotai/kimi-k2.6", "max_tokens"),
    ("nvidia", "gpt-oss-20b-nvidia", "openai/gpt-oss-20b", "max_tokens"),
])
def test_generic_chat_completions_hosts(config, provider, model_id, api_model, limit):
    body = {"model": api_model, "choices": [{"message": {"content": "answer", "reasoning": "thinking"},
                                             "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 20}}
    transport = RecordingTransport(body)
    adapter = make_adapter(provider, config, transport, "key")
    assert isinstance(adapter, ChatCompletionsAdapter) and adapter.provider == provider
    request = adapter.build_request("prompt", model_id, False)
    assert request["model"] == api_model and limit in request
    raw = asyncio.run(adapter.send(request))
    assert transport.calls[0][1] == config.provider(provider)["base_url"] + "/chat/completions"
    answer = adapter.normalise(raw)
    assert (answer.final_text, answer.reasoning_text, answer.output_tokens) == ("answer", "thinking", 20)


def test_error_inside_http_200_is_a_transport_error(config):
    transport = RecordingTransport({"error": {"code": 429, "message": "Rate limit exceeded: free-models-per-day"}})
    adapter = make_adapter("openrouter", config, transport, "key")
    with pytest.raises(TransportError) as exc:
        asyncio.run(adapter.send(adapter.build_request("p", "ernie-5.5-flash", False)))
    assert exc.value.status == 429 and is_quota_exhausted(exc.value.status, str(exc.value))


def test_quota_detection():
    assert is_quota_exhausted(429, "Rate limit reached for model on requests per day (RPD)")
    assert is_quota_exhausted(429, "quotaId: GenerateRequestsPerDayPerProjectPerModel-FreeTier")
    assert not is_quota_exhausted(429, "Rate limit reached on tokens per minute (TPM)")
    assert not is_quota_exhausted(503, "per day")


def test_gemini_search_is_allowed_by_the_planner(config):
    # Grounding with Google Search is Gemini's own tool, so the planner must not demand native_search.
    config = deepcopy(config)
    config.models["models"] = [{**m, "stages": ["A", "B", "C"]} if m["id"] == "gemini-3.8-flash" else m
                               for m in config.models["models"]]
    specs = [s for s in plan_stage(config, "C", 1, roster="budget") if s.model_requested == "gemini-3.8-flash"]
    assert specs and all(s.search_enabled and s.provider == "gemini" for s in specs)


def test_gemini_grounded_answer(config, monkeypatch):
    config = deepcopy(config)  # the fixture is session-scoped
    monkeypatch.setenv("AIM_GEMINI_KEY", "gem-key")
    assert api_key_for("gemini", config) == "gem-key"
    model = {"id": "gemini-test", "provider": "gemini", "stages": ["A", "B", "C"], "rosters": ["budget"]}
    config.models["models"].append(model)
    body = {
        "modelVersion": "gemini-test-001",
        "candidates": [{
            "finishReason": "STOP",
            "content": {"parts": [{"text": "plan the search", "thought": True}, {"text": "1. AAPL 10%"}]},
            "groundingMetadata": {"webSearchQueries": ["AAPL price", "top momentum stocks"],
                                  "groundingChunks": [{"web": {"uri": "https://a.example"}},
                                                      {"web": {"uri": "https://b.example"}}]},
        }],
        "usageMetadata": {"promptTokenCount": 50, "candidatesTokenCount": 30, "thoughtsTokenCount": 70,
                          "toolUsePromptTokenCount": 400},
    }
    transport = RecordingTransport(body)
    adapter = make_adapter("gemini", config, transport, "gem-key")
    assert isinstance(adapter, GeminiAdapter)
    request = adapter.build_request("pick stocks", "gemini-test", True)
    raw = asyncio.run(adapter.send(request))
    method, url, headers, sent = transport.calls[0]
    assert url.endswith("/models/gemini-test:generateContent") and headers["x-goog-api-key"] == "gem-key"
    assert sent["tools"] == [{"google_search": {}}] and "model" not in sent
    answer = adapter.normalise(raw)
    assert answer.final_text == "1. AAPL 10%" and answer.reasoning_text == "plan the search"
    assert (answer.input_tokens, answer.output_tokens, answer.reasoning_tokens) == (450, 100, 70)
    assert answer.search_count == 2 and answer.search_invoked
    assert [event.query_text for event in answer.tool_events] == ["AAPL price", "top momentum stocks"]
    assert answer.tool_events[0].result_urls == ["https://a.example", "https://b.example"]

    blocked = adapter.normalise({"responses": [{"promptFeedback": {"blockReason": "SAFETY"}}],
                                 "search_requested": False})
    assert blocked.refusal_flag and blocked.final_text == "" and blocked.search_count == 0


def test_daily_quota_stops_the_group_without_recording_calls(config, tmp_path):
    config = deepcopy(config)  # the runner below adjusts concurrency in place
    ws = Workspace("test", tmp_path, tmp_path / "docs")
    store = Store(ws.db_path)
    specs = []
    for spec in plan_stage(config, "A", 1, roster="budget"):
        if spec.model_requested in ("ernie-5.5-flash", "particle-1"):
            specs.append(spec)
    quota = TransportError("HTTP 429: free-models-per-day", status=429, retryable=True)
    transport = RecordingTransport(errors=[quota])
    try:
        runner = Runner(ws, config, store, lambda: transport, "quota", None, require_keys=False,
                        unthrottled=True)
        runner.concurrency["openrouter_free"] = 1
        summary = asyncio.run(runner.run(specs))
        assert summary.skipped_quota == len(specs) and summary.completed == 0
        assert len(transport.calls) == 1  # nothing else was sent to the exhausted free tier
        assert len(store.query("SELECT * FROM calls")) == 0  # left unsent for the next run
        assert "quota exhausted for openrouter_free" in summary.messages[-1]
    finally:
        store.close()


def test_gemini_daily_quota_stops_only_that_model(config, tmp_path):
    # Gemini's free-tier quotas are per model, so one used-up model must not stop the others.
    config = deepcopy(config)
    ws = Workspace("test", tmp_path, tmp_path / "docs")
    store = Store(ws.db_path)
    specs = [s for s in plan_stage(config, "A", 1, roster="budget")
             if s.model_requested in ("gemini-3.8-flash", "gemini-3.6-flash")]
    specs.sort(key=lambda s: s.model_requested != "gemini-3.8-flash")  # the exhausted model goes first
    quota = TransportError("HTTP 429: GenerateRequestsPerDayPerProjectPerModel-FreeTier", status=429,
                           retryable=True)
    body = {"modelVersion": "gemini-3.6-flash", "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 3},
            "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "1. AAPL 10%"}]}}]}
    transport = RecordingTransport(body, errors=[quota])
    try:
        runner = Runner(ws, config, store, lambda: transport, "quota", None, require_keys=False,
                        unthrottled=True)
        runner.concurrency["gemini"] = 1
        summary = asyncio.run(runner.run(specs))
        n_38 = sum(s.model_requested == "gemini-3.8-flash" for s in specs)
        assert summary.skipped_quota == n_38 and summary.completed == len(specs) - n_38
        assert "quota exhausted for gemini-3.8-flash" in summary.messages[-1]
    finally:
        store.close()


def test_budget_cap_never_blocks_free_calls(config, tmp_path):
    # A cap too small for any paid call still lets the $0 free-tier calls through.
    config = deepcopy(config)
    ws = Workspace("test", tmp_path, tmp_path / "docs")
    store = Store(ws.db_path)
    specs = [s for s in plan_stage(config, "A", 1, roster="budget")
             if s.model_requested in ("gpt-oss-120b", "kimi-k2.6")]
    body = {"model": "x", "choices": [{"message": {"content": "1. AAPL 10%"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 20}}
    transport = RecordingTransport(body)
    try:
        runner = Runner(ws, config, store, lambda: transport, "cap", 0.0000001, require_keys=False,
                        unthrottled=True)
        summary = asyncio.run(runner.run(specs))
        n_free = sum(s.model_requested == "gpt-oss-120b" for s in specs)
        assert summary.completed == n_free and summary.skipped_budget == len(specs) - n_free
        assert {call[3]["model"] for call in transport.calls} == {"openai/gpt-oss-120b"}
    finally:
        store.close()
