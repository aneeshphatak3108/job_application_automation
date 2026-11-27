import asyncio

import httpx
import pytest

from job_automation.providers import GeminiModel


@pytest.mark.parametrize("status", [429, 503])
def test_gemini_transient_errors_recover(status):
    requests = []

    def respond(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(status, headers={"Retry-After": "0"})
        return httpx.Response(200, json={
            "candidates": [{"content": {"parts": [{"text": "{}"}]}}],
            "usageMetadata": {"totalTokenCount": 20},
        })

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            model = GeminiModel(client, "fixture-key", "gemini-3.5-flash-lite")
            return await model.decide([{"role": "user", "content": "test"}], 100)

    assert asyncio.run(run()) == ("{}", 20)
    assert len(requests) == 2
