"""Google Gemini API (generateContent) with optional Grounding with Google Search for Stage C.

The native API is used rather than Google's OpenAI-compatible endpoint because only the
native response carries ``groundingMetadata``: the search queries the model issued and the
web sources it grounded on. Gemini 3.x bills grounding per executed search query, so the
query count is the search count.
"""

from __future__ import annotations

from typing import Any

from ..settings import api_model_id
from .base import NormalisedResponse, ProviderAdapter, ToolEvent, merge_extra

BLOCKED_FINISH = {"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "RECITATION", "IMAGE_SAFETY"}


class GeminiAdapter(ProviderAdapter):
    provider = "gemini"

    def headers(self) -> dict[str, str]:
        return {"x-goog-api-key": self.api_key or "", "Content-Type": "application/json"}

    def build_request(self, prompt_text: str, model_id: str, search_enabled: bool,
                      params: dict[str, Any] | None = None) -> dict[str, Any]:
        model_cfg = self.config.model(model_id)
        settings = dict(self.config.experiment.get("request", {}).get(self.provider, {}))
        generation: dict[str, Any] = {"maxOutputTokens": int(settings.get("max_output_tokens", 8192))}
        if settings.get("include_thoughts", True):
            generation["thinkingConfig"] = {"includeThoughts": True}
        merge_extra(generation, model_cfg.get("request_extra"))
        merge_extra(generation, (params or {}).get("request_extra"))
        request: dict[str, Any] = {
            "model": api_model_id(model_cfg),
            "contents": [{"role": "user", "parts": [{"text": prompt_text}]}],
            "generationConfig": generation,
        }
        if search_enabled:
            tool = self.config.experiment["search_tools"][self.provider]["default"]["tool"]
            request["tools"] = [dict(tool)]
        return request

    async def send(self, request: dict[str, Any]) -> dict[str, Any]:
        body = dict(request)
        body.pop("model")
        url = f"{self.base_url}/models/{request['model']}:generateContent"
        response = await self.transport.request("POST", url, self.headers(), body)
        return {"provider": self.provider, "responses": [response.json], "http_status": response.status,
                "search_requested": "tools" in request}

    def normalise(self, raw: dict[str, Any]) -> NormalisedResponse:
        body = raw["responses"][-1] or {}
        usage = body.get("usageMetadata") or {}
        candidates = body.get("candidates") or []
        candidate = candidates[0] if candidates else {}
        texts: list[str] = []
        thoughts: list[str] = []
        for part in (candidate.get("content") or {}).get("parts") or []:
            if not isinstance(part, dict) or not isinstance(part.get("text"), str):
                continue
            (thoughts if part.get("thought") else texts).append(part["text"])
        block_reason = (body.get("promptFeedback") or {}).get("blockReason")
        finish = candidate.get("finishReason") or (f"prompt_blocked:{block_reason}" if block_reason else None)
        refusal = bool(block_reason) or finish in BLOCKED_FINISH

        events: list[ToolEvent] = []
        grounding = candidate.get("groundingMetadata") or {}
        urls: list[str] = []
        for chunk in grounding.get("groundingChunks") or []:
            uri = ((chunk or {}).get("web") or {}).get("uri")
            if uri and uri not in urls:
                urls.append(uri)
        queries: list[str] = []
        for query in grounding.get("webSearchQueries") or []:
            if isinstance(query, str) and query.strip():
                queries.append(query)
        for query in queries:
            events.append(ToolEvent(event_idx=len(events), provider_event_type="google_search", query_text=query,
                                    query_visible=True, result_urls=urls, action_type="search", executed=True))
        if not queries and urls:  # grounded without visible queries
            events.append(ToolEvent(event_idx=0, provider_event_type="google_search", result_urls=urls,
                                    action_type="search", executed=True))
        searched = raw.get("search_requested", False)
        search_count = len(queries) if searched else 0
        search_invoked = bool(events) if searched else False

        visible = usage.get("candidatesTokenCount")
        thinking = usage.get("thoughtsTokenCount")
        output_tokens = None if visible is None and thinking is None else int(visible or 0) + int(thinking or 0)
        input_tokens = usage.get("promptTokenCount")
        if input_tokens is not None and usage.get("toolUsePromptTokenCount"):
            input_tokens = int(input_tokens) + int(usage["toolUsePromptTokenCount"])
        return NormalisedResponse(
            final_text="".join(texts).strip(), reasoning_text="\n".join(thoughts).strip(), tool_events=events,
            search_count=search_count, input_tokens=input_tokens, output_tokens=output_tokens,
            reasoning_tokens=thinking, model_returned=body.get("modelVersion"), stop_reason=finish,
            refusal_flag=refusal, search_invoked=search_invoked,
        )

    async def list_models(self) -> list[str]:
        ids: list[str] = []
        token = None
        while True:
            url = self.base_url + "/models?pageSize=1000" + (f"&pageToken={token}" if token else "")
            payload = (await self.transport.request("GET", url, self.headers())).json or {}
            for row in payload.get("models") or []:
                name = str(row.get("name", ""))
                methods = row.get("supportedGenerationMethods") or ["generateContent"]
                if name and "generateContent" in methods:
                    ids.append(name.removeprefix("models/"))
            token = payload.get("nextPageToken")
            if not token:
                return ids
