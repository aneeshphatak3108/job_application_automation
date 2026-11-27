"""Public HTTP with a single outbound policy for discovery and retrieval."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import socket
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from math import ceil, isfinite
from time import monotonic
from typing import Callable
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import httpx
from protego import Protego

USER_AGENT = "JobAutomation/0.1"
MAX_BODY = 8 * 1024 * 1024
MAX_RETRY_WAIT = 10
ROBOTS_BACKOFF = (5, 10, 30)
SENSITIVE_KEY = re.compile(
    r"auth|token|secret|pass(?:word|wd)|session|cookie|signature|credential|"
    r"api.?key|^key$|csrf|saml|oauth|^sig$|^code$|jwt",
    re.I,
)


class Blocked(ValueError):
    """A request violated the public HTTP policy."""


class RobotsAccessDenied(Blocked):
    """The server refused access to its robots.txt file."""

    def __init__(self, host: str, status: int):
        super().__init__(f"could not establish robots.txt policy (HTTP {status}) on {host}")
        self.status = status


class RobotsRateLimited(Blocked):
    status = 429

    def __init__(self, host: str, retry_after: float):
        self.retry_after = retry_after
        self.retry_after_seconds = ceil(retry_after) if isfinite(retry_after) else None
        wait = (
            f"retry after {self.retry_after_seconds}s" if self.retry_after_seconds is not None
            else "retry requested later"
        )
        super().__init__(f"could not establish robots.txt policy (HTTP 429) on {host} ({wait})")


@dataclass(frozen=True)
class _RobotsDenial:
    host: str
    status: int
    ashby_public_feed: bool


@dataclass(frozen=True)
class _RobotsCooldown:
    host: str
    retry_at: float
    backoff_step: int


class FetchError(Exception):
    """A public request failed without exposing response content or URLs."""

    def __init__(self, reason: str, status: int | None = None):
        super().__init__(reason)
        self.status = status


def _robots_retry_delay(value: str, fallback: int) -> float:
    value = value.strip()
    if not value:
        return fallback
    if value.isascii() and value.isdecimal():
        digits = value.lstrip("0") or "0"
        return max(1, int(digits)) if len(digits) <= 9 else float("inf")
    try:
        date = parsedate_to_datetime(value)
    except (ValueError, OverflowError):
        return float("inf")
    if date.tzinfo is None:
        date = date.replace(tzinfo=timezone.utc)
    return max(1, (date - datetime.now(timezone.utc)).total_seconds())


def public_url(value: str, *, require_https: bool = False) -> str:
    if not isinstance(value, str) or not value or len(value) > 2048:
        raise Blocked("invalid URL length or type")
    if "\\" in value or re.search(r"[\x00-\x20\x7f]", value):
        raise Blocked("URL contains unsafe characters")
    try:
        parsed = urlsplit(value)
        host = (parsed.hostname or "").encode("idna").decode().lower().rstrip(".")
        port = parsed.port
    except (ValueError, UnicodeError) as exc:
        raise Blocked("invalid URL host or port") from exc
    if parsed.scheme not in ({"https"} if require_https else {"http", "https"}):
        raise Blocked("unsupported URL scheme")
    if parsed.username is not None or parsed.password is not None:
        raise Blocked("URL credentials are forbidden")
    if port not in (None, 443 if parsed.scheme == "https" else 80):
        raise Blocked("nonstandard port")
    if not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}", host):
        raise Blocked("expected a public DNS hostname")
    if host.endswith((".local", ".internal", ".localhost", ".invalid", ".test", ".onion", ".home.arpa")):
        raise Blocked("internal destination")
    if any(SENSITIVE_KEY.search(key) for key, _ in parse_qsl(parsed.query)):
        raise Blocked("credential-like URL parameter")
    return urlunsplit((parsed.scheme, host, parsed.path or "/", parsed.query, ""))


def endpoint(value: str) -> str:
    """Return an HTTPS origin and path, without query parameters."""
    parsed = urlsplit(public_url(value, require_https=True))
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))


def canonical_job_url(value: str) -> str:
    parsed = urlsplit(public_url(value))
    query = sorted((key, item) for key, item in parse_qsl(parsed.query, keep_blank_values=True)
                   if not key.lower().startswith("utm_") and key.lower() not in {
                       "source", "ref", "gh_src", "lever-source", "fbclid", "gclid",
                   })
    return urlunsplit(("https", parsed.netloc, parsed.path.rstrip("/") or "/", urlencode(query), ""))


@dataclass(frozen=True)
class PublicResponse:
    url: str
    status: int
    headers: dict[str, str]
    body: bytes

    def json(self):
        try:
            return json.loads(self.body)
        except (ValueError, UnicodeError, RecursionError) as exc:
            raise FetchError("invalid JSON response") from exc


# The caller supplies the exact trusted POST operation. A URL or method from
# an agent or external page never grants this capability.
PostPolicy = Callable[[str, dict], bool]


class PublicHttp:
    def __init__(self, *, concurrency: int = 12, per_host_delay: float = 0.35):
        self._slots = asyncio.Semaphore(concurrency)
        self._delay = per_host_delay
        self._next: dict[str, float] = {}
        self._robots: dict[str, Protego | _RobotsDenial] = {}
        self._robots_locks: dict[str, asyncio.Lock] = {}
        self._robots_cooldowns: dict[str, _RobotsCooldown] = {}
        # A connection to a pinned IP must never be reused for another hostname.
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(7, connect=4), trust_env=False,
            limits=httpx.Limits(max_connections=concurrency, max_keepalive_connections=0),
        )

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        await self._client.aclose()

    async def _resolve(self, host: str, port: int) -> str:
        try:
            answers = await asyncio.get_running_loop().getaddrinfo(
                host, port, type=socket.SOCK_STREAM,
            )
        except OSError as exc:
            raise FetchError("DNS lookup failed") from exc
        addresses = {ipaddress.ip_address(info[4][0]) for info in answers}
        if not addresses or any(
            not address.is_global or address.is_multicast or address.is_reserved
            or getattr(address, "ipv4_mapped", None) is not None
            or getattr(address, "teredo", None) is not None
            or getattr(address, "sixtofour", None) is not None
            or (address.version == 6 and address not in ipaddress.ip_network("2000::/3"))
            for address in addresses
        ):
            raise Blocked("DNS returned a non-public address")
        return str(sorted(addresses, key=lambda address: (address.version, int(address)))[0])

    async def _request(self, method, url, body, max_body, accept, *, html_prefix=False):
        parsed = urlsplit(url)
        host = parsed.hostname
        async with self._slots:
            loop = asyncio.get_running_loop()
            now = loop.time()
            start = max(now, self._next.get(host, now))
            self._next[host] = start + self._delay
            await asyncio.sleep(start - now)
            ip = await self._resolve(host, 443 if parsed.scheme == "https" else 80)
            target = httpx.URL(url).copy_with(host=ip)
            # build_request would merge cookies from the client jar.
            request = httpx.Request(method, target, headers={
                "Host": host, "User-Agent": USER_AGENT, "Accept": accept,
                "Accept-Encoding": "identity",
            }, json=body, extensions={"sni_hostname": host})
            response = await self._client.send(request, stream=True)
            try:
                headers = dict(response.headers)
                if response.is_redirect or response.status_code >= 400:
                    return PublicResponse(url, response.status_code, headers, b"")
                encoding = headers.get("content-encoding", "identity").lower()
                if encoding != "identity":
                    raise FetchError("unexpected compressed response")
                chunks = bytearray()
                async for chunk in response.aiter_raw():
                    if len(chunks) + len(chunk) > max_body:
                        media_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
                        if html_prefix and media_type in {"text/html", "application/xhtml+xml"}:
                            chunks.extend(chunk[:max_body - len(chunks)])
                            return PublicResponse(url, response.status_code, headers, bytes(chunks))
                        raise FetchError("response exceeds size limit")
                    chunks.extend(chunk)
                return PublicResponse(url, response.status_code, headers, bytes(chunks))
            finally:
                await response.aclose()
                self._client.cookies.clear()

    async def _robots_allowed(self, url, method):
        parsed = urlsplit(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        if origin not in self._robots:
            lock = self._robots_locks.setdefault(origin, asyncio.Lock())
            async with lock:
                if origin not in self._robots:
                    cooldown = self._robots_cooldowns.get(origin)
                    if cooldown and (remaining := cooldown.retry_at - monotonic()) > 0:
                        raise RobotsRateLimited(cooldown.host, remaining)
                    current = origin + "/robots.txt"
                    for _ in range(6):
                        result = await self._request("GET", current, None, 512_000, "text/plain")
                        if result.status not in {301, 302, 303, 307, 308}:
                            break
                        location = result.headers.get("location")
                        if not location:
                            raise Blocked("robots.txt redirect has no destination")
                        # Robots rules apply to the original origin even when
                        # a public HTTPS redirect serves the file elsewhere.
                        current = public_url(urljoin(current, location), require_https=current.startswith("https:"))
                    # RFC 9309 permits crawling when robots.txt is unavailable.
                    # Some Workday hosts return 422 for this missing route.
                    if result.status in {404, 410, 422}:
                        self._robots[origin] = Protego.parse("")
                    elif result.status == 200:
                        self._robots[origin] = Protego.parse(result.body.decode("utf-8", errors="replace"))
                    elif result.status in {401, 403}:
                        self._robots[origin] = _RobotsDenial(
                            urlsplit(current).hostname, result.status,
                            origin == "https://api.ashbyhq.com" and current == origin + "/robots.txt"
                            and result.status == 401 and "www-authenticate" not in result.headers,
                        )
                    elif result.status == 429:
                        step = min(cooldown.backoff_step + 1, len(ROBOTS_BACKOFF) - 1) if cooldown else 0
                        wait = _robots_retry_delay(result.headers.get("retry-after", ""), ROBOTS_BACKOFF[step])
                        host = urlsplit(current).hostname
                        self._robots_cooldowns[origin] = _RobotsCooldown(host, monotonic() + wait, step)
                        raise RobotsRateLimited(host, wait)
                    else:
                        raise Blocked(f"could not establish robots.txt policy (HTTP {result.status})")
                    self._robots_cooldowns.pop(origin, None)
        policy = self._robots[origin]
        if isinstance(policy, _RobotsDenial):
            # Ashby explicitly documents this unauthenticated endpoint:
            # https://developers.ashbyhq.com/docs/public-job-posting-api
            if policy.ashby_public_feed and method == "GET" and re.fullmatch(
                r"/posting-api/job-board/[A-Za-z0-9_-]+", parsed.path,
            ):
                return
            raise RobotsAccessDenied(policy.host, policy.status)
        if not policy.can_fetch(url, USER_AGENT):
            raise Blocked("robots.txt disallows this request")

    async def sitemaps(self, url: str):
        url = public_url(url)
        await self._robots_allowed(url, "GET")
        parsed = urlsplit(url)
        rules = self._robots.get(f"{parsed.scheme}://{parsed.netloc}")
        return rules.sitemaps if isinstance(rules, Protego) else ()

    async def fetch(
        self, url: str, *, method: str = "GET", body: dict | None = None,
        post_policy: PostPolicy | None = None, accept: str = "*/*",
        max_body: int = MAX_BODY, retries: int = 2, redirect_hosts: set[str] | None = None,
        html_prefix: bool = False,
    ) -> PublicResponse:
        url = public_url(url, require_https=method == "POST")
        if method == "POST":
            if body is None or len(json.dumps(body, allow_nan=False)) > 4096:
                raise Blocked("invalid POST payload")
            if not post_policy or not post_policy(url, body):
                raise Blocked("POST operation is not authorized")
        elif method != "GET" or body is not None:
            raise Blocked("only public reads are permitted")
        if redirect_hosts is not None and urlsplit(url).hostname not in redirect_hosts:
            raise Blocked("destination outside the allowed hosts")
        for attempt in range(retries + 1):
            try:
                async with asyncio.timeout(25):
                    result = await self._follow(url, method, body, accept, max_body, redirect_hosts, html_prefix)
                if result.status in {408, 429, 500, 502, 503, 504} and attempt < retries:
                    wait = result.headers.get("retry-after", "")
                    if wait.isascii() and wait.isdecimal() and len(wait) < 7:
                        if int(wait) > MAX_RETRY_WAIT:
                            raise FetchError(f"HTTP {result.status}; retry requested later", result.status)
                        await asyncio.sleep(max(int(wait), 2 ** attempt))
                    elif wait:
                        raise FetchError(f"HTTP {result.status}; retry requested later", result.status)
                    else:
                        await asyncio.sleep(2 ** attempt)
                    continue
                if not 200 <= result.status < 300:
                    raise FetchError(f"HTTP {result.status}", result.status)
                return result
            except RobotsRateLimited as exc:
                if attempt == retries or exc.retry_after > MAX_RETRY_WAIT:
                    raise
                await asyncio.sleep(max(exc.retry_after, min(2 ** attempt, MAX_RETRY_WAIT)))
            except (httpx.TransportError, TimeoutError):
                if attempt == retries:
                    raise FetchError("network request timed out or failed") from None
                await asyncio.sleep(2 ** attempt)
        raise AssertionError("unreachable")

    async def _follow(self, url, method, body, accept, max_body, redirect_hosts, html_prefix=False):
        for _ in range(5):
            await self._robots_allowed(url, method)
            options = {"html_prefix": True} if html_prefix else {}
            result = await self._request(method, url, body, max_body, accept, **options)
            if result.status not in {301, 302, 303, 307, 308}:
                return result
            if method != "GET" or not result.headers.get("location"):
                raise Blocked("unsafe redirect")
            target = public_url(urljoin(url, result.headers["location"]), require_https=url.startswith("https:"))
            if redirect_hosts is not None and urlsplit(target).hostname not in redirect_hosts:
                raise Blocked("redirect outside the allowed hosts")
            url = target
        raise Blocked("too many redirects")
