import asyncio
import json
import os
import socket
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from job_automation import net
from job_automation.browser import Browser
from job_automation.models import Custom, Detail
from job_automation.net import Blocked, PublicHttp, PublicResponse, RobotsRateLimited, public_url


@pytest.mark.parametrize("url", [
    "file:///etc/passwd", "https://localhost/", "https://10.0.0.1/", "https://[::1]/",
    "https://safe.com@other.com/", "https://api.internal/", "https://site.com:8443/",
    "https://site.com\\other.com", "https://site.com/jobs?access_token=secret",
    "https://site.com/jobs?%61uthorization=secret", "https://site.com/jobs\n",
])
def test_rejects_unsafe_urls(url):
    with pytest.raises(Blocked):
        public_url(url)


def test_rejects_unsafe_custom_configurations():
    base = {"url": "https://site.com/jobs", "records": "jobs",
            "fields": {"title": "title", "url": "url", "description": "description"}}
    with pytest.raises(ValidationError):
        Custom(**base, method="POST", body={"access_token": "secret"})
    with pytest.raises(ValidationError):
        Custom(**{**base, "url": "https://site.com/jobs?x=1&x=2"})
    with pytest.raises(ValidationError):
        Detail(url_template="https://{id}.site.com/jobs", description="description")


class Stream(httpx.AsyncByteStream):
    def __init__(self, payload):
        self.payload = payload

    async def __aiter__(self):
        yield self.payload


def test_pins_public_dns_and_checks_redirects_and_robots(monkeypatch):
    async def run():
        async def resolve(host, port, **_):
            address = "127.0.0.1" if host == "private.site.com" else "8.8.8.8"
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))]

        requests = []

        def transport(request):
            requests.append(request)
            assert request.url.host == "8.8.8.8"
            assert request.headers["host"] == request.extensions["sni_hostname"] == "site.com"
            assert "cookie" not in request.headers
            if request.url.path == "/robots.txt":
                return httpx.Response(200, stream=Stream(b"User-agent: *\nDisallow: /blocked"))
            if request.url.path == "/redirect":
                return httpx.Response(302, headers={"location": "https://private.site.com/"})
            return httpx.Response(200, headers={"set-cookie": "thing=secret"}, stream=Stream(b"{}"))

        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "getaddrinfo", resolve)
        async with PublicHttp(per_host_delay=0) as http:
            await http._client.aclose()
            http._client = httpx.AsyncClient(transport=httpx.MockTransport(transport))
            assert (await http.fetch("https://site.com/jobs")).json() == {}
            with pytest.raises(Blocked, match="robots.txt"):
                await http.fetch("https://site.com/blocked")
            with pytest.raises(Blocked, match="non-public"):
                await http.fetch("https://site.com/redirect")
            with pytest.raises(Blocked, match="not authorized"):
                await http.fetch("https://site.com/jobs", method="POST", body={})
            assert [r.url.path for r in requests] == ["/robots.txt", "/jobs", "/redirect"]

    asyncio.run(run())


@pytest.mark.skipif(not os.environ.get("JOB_AUTOMATION_TEST_BROWSER"), reason="requires an isolated Chromium runtime")
def test_isolated_browser_brokers_reads_and_observes_blocked_writes():
    url = "https://site.com/careers"
    api = "https://site.com/jobs"
    calls = []

    class Fixture:
        async def fetch(self, address, **kwargs):
            calls.append(address)
            if address == url:
                data = b"""<script>
                    fetch('/jobs');
                    fetch('/submit', {method: 'POST', body: 'ignored'});
                    </script>"""
                content_type = "text/html"
            else:
                assert address == api
                data = json.dumps({"jobs": [{"title": "Engineer", "api_key": "ignored"}]}).encode()
                content_type = "application/json"
            return PublicResponse(address, 200, {"content-type": content_type}, data)

    browser = Browser(Fixture(), executable=Path(os.environ["JOB_AUTOMATION_TEST_BROWSER"]))
    observations = asyncio.run(browser.inspect(url))
    assert calls == [url, api]
    assert any(item.method == "GET" and item.sample == {"jobs": [{"title": "Engineer"}]} for item in observations)
    assert any(item.method == "POST" and item.url == "https://site.com/submit" for item in observations)


def test_public_robots_redirect_applies_to_original_host(monkeypatch):
    async def run():
        origin = "https://site.com"
        rules = "https://rules.site.net/robots.txt"

        async def request(method, url, body, max_body, accept):
            if url == origin + "/robots.txt":
                return PublicResponse(url, 302, {"location": rules}, b"")
            if url == rules:
                return PublicResponse(url, 200, {}, b"User-agent: *\nDisallow: /blocked")
            return PublicResponse(url, 200, {}, b"{}")

        async with PublicHttp(per_host_delay=0) as http:
            monkeypatch.setattr(http, "_request", request)
            with pytest.raises(Blocked, match="disallows"):
                await http.fetch(origin + "/blocked")
            assert (await http.fetch(origin + "/jobs")).json() == {}

    asyncio.run(run())


def test_ashby_public_feed_only_when_robots_route_requires_auth(monkeypatch):
    from job_automation.net import FetchError

    async def run():
        origin = "https://api.ashbyhq.com"
        feed = origin + "/posting-api/job-board/example"
        feed_status = 200

        async def request(method, url, body, max_body, accept):
            if url == origin + "/robots.txt":
                return PublicResponse(url, 401, {}, b"")
            assert url == feed
            return PublicResponse(url, feed_status, {}, b"{}")

        async with PublicHttp(per_host_delay=0) as http:
            monkeypatch.setattr(http, "_request", request)
            with pytest.raises(Blocked, match="robots.txt"):
                await http.fetch(origin + "/other")
            assert (await http.fetch(feed)).json() == {}
            feed_status = 401
            with pytest.raises(FetchError, match="HTTP 401"):
                await http.fetch(feed)

    asyncio.run(run())


def test_robots_access_denial_is_cached_only_for_the_blocked_origin(monkeypatch):
    from job_automation.net import RobotsAccessDenied

    async def run():
        home = "https://www.site.com"
        careers = "https://careers.site.com"
        requests = []

        async def request(method, url, body, max_body, accept):
            requests.append(url)
            if url == home + "/robots.txt":
                return PublicResponse(url, 403, {}, b"")
            if url == careers + "/robots.txt":
                return PublicResponse(url, 404, {}, b"")
            return PublicResponse(url, 200, {}, b"{}")

        async with PublicHttp(per_host_delay=0) as http:
            monkeypatch.setattr(http, "_request", request)
            for path in ("/", "/careers"):
                with pytest.raises(RobotsAccessDenied, match="www.site.com"):
                    await http.fetch(home + path)
            assert (await http.fetch(careers + "/jobs")).json() == {}
        assert requests == [home + "/robots.txt", careers + "/robots.txt", careers + "/jobs"]

    asyncio.run(run())


@pytest.fixture
def retry_clock(monkeypatch):
    waits = []

    async def sleep(delay):
        waits.append(delay)

    monkeypatch.setattr(net, "monotonic", lambda: sum(waits))
    monkeypatch.setattr(net.asyncio, "sleep", sleep)
    return waits


@pytest.mark.parametrize("retry_after", ["3", "Wed, 01 Jan 2025 00:00:03 GMT"])
def test_robots_429_honors_retry_after_before_reading_listings(monkeypatch, retry_clock, retry_after):
    class FrozenClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2025, 1, 1, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(net, "datetime", FrozenClock)

    async def run():
        origin = "https://careers.site.com"
        requests = []

        async def request(method, url, body, max_body, accept):
            requests.append(url)
            if len(requests) == 1:
                return PublicResponse(url, 429, {"retry-after": retry_after}, b"")
            if url == origin + "/robots.txt":
                return PublicResponse(url, 200, {}, b"User-agent: *\nDisallow: /blocked")
            return PublicResponse(url, 200, {}, b"{}")

        async with PublicHttp(per_host_delay=0) as http:
            monkeypatch.setattr(http, "_request", request)
            assert (await http.fetch(origin + "/jobs")).json() == {}
            with pytest.raises(Blocked, match="disallows"):
                await http.fetch(origin + "/blocked")
        assert requests == [origin + "/robots.txt", origin + "/robots.txt", origin + "/jobs"]
        assert retry_clock == [3]

    asyncio.run(run())


def test_long_robots_cooldown_defers_fallback_attempts_on_same_origin(monkeypatch, retry_clock):
    async def run():
        origin = "https://careers.site.com"
        alternate = "https://www.site.com"
        requests = []

        async def request(method, url, body, max_body, accept):
            requests.append(url)
            if url == origin + "/robots.txt" and sum(retry_clock) < 90:
                return PublicResponse(url, 429, {"retry-after": "90"}, b"")
            if url.endswith("/robots.txt"):
                return PublicResponse(url, 404, {}, b"")
            return PublicResponse(url, 200, {}, b"{}")

        async with PublicHttp(per_host_delay=0) as http:
            monkeypatch.setattr(http, "_request", request)
            for path in ("/jobs", "/other"):
                with pytest.raises(RobotsRateLimited, match=r"careers\.site\.com \(retry after 90s\)"):
                    await http.fetch(origin + path)
            assert retry_clock == []
            assert (await http.fetch(alternate + "/jobs")).json() == {}
            assert requests == [origin + "/robots.txt", alternate + "/robots.txt", alternate + "/jobs"]
            await asyncio.sleep(90)
            assert (await http.fetch(origin + "/jobs")).json() == {}
            assert requests[-2:] == [origin + "/robots.txt", origin + "/jobs"]

    asyncio.run(run())


def test_robots_429_without_retry_after_uses_bounded_backoff(monkeypatch, retry_clock):
    async def run():
        requests = []

        async def request(method, url, body, max_body, accept):
            requests.append(url)
            return PublicResponse(url, 429, {}, b"")

        async with PublicHttp(per_host_delay=0) as http:
            monkeypatch.setattr(http, "_request", request)
            with pytest.raises(RobotsRateLimited, match="retry after 30s"):
                await http.fetch("https://site.com/jobs")
            with pytest.raises(RobotsRateLimited):
                await http.fetch("https://site.com/other")
        assert retry_clock == [5, 10]
        assert requests == ["https://site.com/robots.txt"] * 3

    asyncio.run(run())


def test_only_html_discovery_can_read_a_bounded_prefix(monkeypatch):
    from job_automation.net import FetchError

    async def run():
        async def resolve(host, port):
            return "8.8.8.8"

        def transport(request):
            if request.url.path == "/robots.txt":
                return httpx.Response(404)
            media = "text/html" if request.url.path == "/careers" else "application/json"
            return httpx.Response(200, headers={"content-type": media}, stream=Stream(b"1234567890"))

        async with PublicHttp(per_host_delay=0) as http:
            monkeypatch.setattr(http, "_resolve", resolve)
            await http._client.aclose()
            http._client = httpx.AsyncClient(transport=httpx.MockTransport(transport))
            response = await http.fetch("https://site.com/careers", max_body=5, html_prefix=True)
            assert response.body == b"12345"
            with pytest.raises(FetchError, match="size limit"):
                await http.fetch("https://site.com/careers", max_body=5)
            with pytest.raises(FetchError, match="size limit"):
                await http.fetch("https://site.com/jobs", max_body=5, html_prefix=True)

    asyncio.run(run())
