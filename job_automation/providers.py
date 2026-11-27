"""Provider clients. Credentials stay in the trusted runtime."""

from __future__ import annotations

import asyncio
import json
import re

import httpx

from .harness import AgentError
from .net import FetchError


async def _json_request(client, method, url, *, gemini_retries=False, **kwargs):
    try:
        for attempt in range(3 if gemini_retries else 1):
            async with client.stream(method, url, **kwargs) as response:
                if response.is_success:
                    data = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(data) + len(chunk) > 1_000_000:
                            raise FetchError("provider response exceeds size limit")
                        data.extend(chunk)
                    return json.loads(data)
                status = response.status_code
                retry_after = response.headers.get("Retry-After")
                delay = None
                if retry_after is not None and re.fullmatch(r"[0-9]{1,3}", retry_after):
                    delay = int(retry_after)
                elif retry_after is None and status == 503:
                    delay = 2 ** attempt
                if not gemini_retries or status not in {429, 503} or attempt == 2 or delay is None or delay > 30:
                    raise FetchError(f"provider returned HTTP {status}", status)
            await asyncio.sleep(delay)
    except (httpx.TransportError, ValueError, RecursionError) as exc:
        raise FetchError("invalid or unavailable provider response") from exc


class OpenAIModel:
    def __init__(self, client: httpx.AsyncClient, key: str, model: str):
        self.client, self.key, self.model = client, key, model

    async def decide(self, messages, max_tokens):
        try:
            data = await _json_request(
                self.client, "POST", "https://api.openai.com/v1/chat/completions",
                headers={"Authorization": f"Bearer {self.key}"},
                json={
                    "model": self.model, "messages": messages, "max_completion_tokens": max_tokens,
                    "response_format": {"type": "json_object"}, "store": False,
                },
            )
            response = data["choices"][0]["message"]["content"]
            tokens = data["usage"]["total_tokens"]
            if not isinstance(response, str) or not isinstance(tokens, int):
                raise ValueError
            return response, tokens
        except (FetchError, KeyError, IndexError, TypeError, ValueError) as exc:
            raise AgentError(str(exc) if isinstance(exc, FetchError) else "invalid model response") from None


class GeminiModel:
    def __init__(self, client: httpx.AsyncClient, key: str, model: str):
        model = model.removeprefix("models/")
        if not re.fullmatch(r"gemini-[a-z0-9][a-z0-9.-]{0,119}", model):
            raise ValueError("set JOB_AUTOMATION_MODEL to a Gemini model ID such as gemini-3.5-flash-lite")
        self.client, self.key, self.model = client, key, model

    async def decide(self, messages, max_tokens):
        instructions = []
        contents = []
        for message in messages:
            part = {"text": message["content"]}
            role = message["role"]
            if role == "system":
                instructions.append(part)
            else:
                contents.append({"role": "model" if role == "assistant" else "user", "parts": [part]})

        try:
            data = await _json_request(
                self.client, "POST",
                f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent",
                gemini_retries=True,
                headers={"x-goog-api-key": self.key},
                json={
                    "systemInstruction": {"parts": instructions},
                    "contents": contents,
                    "generationConfig": {"responseMimeType": "application/json", "maxOutputTokens": max_tokens},
                },
            )
            parts = data["candidates"][0]["content"]["parts"]
            response = "".join(
                part["text"] for part in parts
                if isinstance(part, dict) and isinstance(part.get("text"), str) and not part.get("thought")
            )
            tokens = data["usageMetadata"]["totalTokenCount"]
            if not response.strip() or type(tokens) is not int or tokens < 0:
                raise ValueError
            return response, tokens
        except FetchError as exc:
            if exc.status == 429:
                raise AgentError("Gemini returned HTTP 429. Check the project's model quota in Google AI Studio.") from None
            if exc.status == 503:
                raise AgentError("Gemini returned HTTP 503. The model is temporarily unavailable.") from None
            raise AgentError(f"Gemini {exc}") from None
        except (KeyError, IndexError, TypeError, ValueError):
            raise AgentError("invalid or empty Gemini model response") from None


class BraveSearch:
    def __init__(self, client: httpx.AsyncClient, key: str):
        self.client, self.key = client, key

    async def search(self, query):
        data = await _json_request(
            self.client, "GET", "https://api.search.brave.com/res/v1/web/search",
            headers={"X-Subscription-Token": self.key, "Accept": "application/json"},
            params={"q": query, "count": 8, "result_filter": "web"},
        )
        if not isinstance(data, dict) or not isinstance(data.get("web", {}), dict):
            raise FetchError("invalid search result")
        return _search_results(data.get("web", {}).get("results", []), "description")


class TavilySearch:
    def __init__(self, client: httpx.AsyncClient, key: str):
        self.client, self.key = client, key

    async def search(self, query):
        hits, _ = await self._search(query, include_answer=False)
        return hits

    async def search_with_answer(self, query):
        return await self._search(query, include_answer=True)

    async def _search(self, query, *, include_answer):
        data = await _json_request(
            self.client, "POST", "https://api.tavily.com/search",
            headers={"Authorization": f"Bearer {self.key}"},
            json={
                "query": query, "max_results": 8, "search_depth": "basic",
                "auto_parameters": False, "include_answer": include_answer, "include_raw_content": False,
            },
        )
        if not isinstance(data, dict):
            raise FetchError("invalid search result")
        answer = data.get("answer")
        answer = answer.strip()[:2000] or None if isinstance(answer, str) else None
        return _search_results(data.get("results"), "content"), answer


def _search_results(results, snippet_field):
    if not isinstance(results, list):
        raise FetchError("invalid search result")
    return [
        {
            "url": item["url"],
            "title": str(item.get("title", ""))[:500],
            "description": str(item.get(snippet_field, ""))[:500],
        }
        for item in results[:8]
        if isinstance(item, dict) and isinstance(item.get("url"), str) and 0 < len(item["url"]) <= 2048
    ]
