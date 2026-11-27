"""Launch the browser with an empty environment and broker public reads."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import sysconfig
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .harness import Audit
from .net import Blocked, FetchError, PublicHttp, SENSITIVE_KEY, public_url

MAX_REQUESTS = 48
MAX_DOCUMENT = 1_500_000
FORWARDED_HEADERS = {
    "content-type", "content-security-policy", "access-control-allow-origin",
    "access-control-allow-headers", "access-control-allow-methods", "cross-origin-resource-policy",
}


@dataclass
class Observation:
    url: str
    method: str
    sample: object = None
    body: dict | None = None


def observed_body(value):
    if not isinstance(value, str) or len(value) > 2048:
        return None
    try:
        result = json.loads(value)
    except (ValueError, RecursionError):
        return None
    if not isinstance(result, dict) or any(
        SENSITIVE_KEY.search(key) or type(item) not in {str, int, float, bool, type(None)}
        for key, item in result.items()
    ):
        return None
    return result


def json_sample(value, depth=0):
    if depth >= 6:
        return None
    if isinstance(value, dict):
        return {key: json_sample(item, depth + 1) for key, item in list(value.items())[:30]
                if len(key) <= 120 and not SENSITIVE_KEY.search(key)}
    if isinstance(value, list):
        return [json_sample(item, depth + 1) for item in value[:2]]
    return value[:260] if isinstance(value, str) else value


class Browser:
    def __init__(self, http: PublicHttp, cache: Path | None = None, executable: Path | None = None,
                 *, audit: Audit | None = None):
        self.http = http
        self.cache = cache or Path.home() / ".cache" / "ms-playwright"
        self.executable = executable
        self.audit = audit

    def command(self):
        bwrap = shutil.which("bwrap")
        executable = self.executable
        if executable is None and not self.cache.is_dir():
            chrome = Path("/opt/google/chrome/chrome")
            if chrome.is_file():
                executable = chrome
        if sys.platform != "linux" or not bwrap or (not executable and not self.cache.is_dir()):
            raise FetchError("browser discovery requires Linux, bubblewrap and Playwright Chromium")
        python = Path(sys._base_executable).resolve()
        runtime = Path(sys.base_prefix).resolve()
        packages = sorted({Path(sysconfig.get_path(name)).resolve() for name in ("purelib", "platlib")})
        worker = Path(__file__).with_name("browser_worker.py").resolve()
        # Never make the repository or the user's home visible to the worker.
        protected = (Path.home().resolve(), Path.cwd().resolve(), worker.parent, worker.parent.parent)
        mounts = {runtime}
        browser = []
        if executable:
            executable = executable.resolve()
            if not executable.is_file() or not os.access(executable, os.X_OK):
                raise FetchError("configured Chromium executable is unavailable")
            mounts.add(executable.parent)
            browser += ["--setenv", "BROWSER_EXECUTABLE", str(executable)]
        else:
            cache = self.cache.resolve()
            mounts.add(cache)
            browser += ["--setenv", "PLAYWRIGHT_BROWSERS_PATH", str(cache)]
        if any(path == root or path in root.parents for path in (*mounts, *packages) for root in protected):
            raise FetchError("browser runtime paths overlap protected directories")
        args = [
            bwrap, "--unshare-all", "--die-with-parent", "--new-session",
            "--setenv", "HOME", "/tmp", "--setenv", "PATH", "/usr/bin:/bin",
            "--setenv", "TMPDIR", "/tmp", *browser,
            "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
        ]
        for path in ("/usr", "/lib", "/lib64", "/bin", "/etc/ld.so.cache", "/etc/fonts"):
            if Path(path).exists():
                args.extend(("--ro-bind", path, path))
        for path in sorted(mounts, key=lambda path: len(path.parts)):
            if not path.is_relative_to("/usr"):
                args.extend(("--ro-bind", str(path), str(path)))
        sites = [f"/worker-site-{index}" for index in range(len(packages))]
        for path, target in zip(packages, sites):
            args.extend(("--ro-bind", str(path), target))
        args.extend(("--ro-bind", str(worker), "/worker.py", "--chdir", "/tmp",
                     str(python), "-I", "-S", "/worker.py", *sites))
        return args

    async def inspect(self, url: str) -> list[Observation]:
        url = public_url(url)
        try:
            process = await asyncio.create_subprocess_exec(
                *self.command(), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, env={"PATH": os.defpath},
                limit=16_384,
            )
        except OSError as exc:
            raise FetchError("could not start isolated browser") from exc
        observations = {}
        try:
            async with asyncio.timeout(28):
                await self._send(process, {"url": url})
                for _ in range(MAX_REQUESTS + 1):
                    line = await process.stdout.readline()
                    if not line:
                        raise FetchError("isolated browser worker exited unexpectedly")
                    request = json.loads(line)
                    if request == {"done": True}:
                        break
                    await self._request(process, request, observations)
                else:
                    raise FetchError("browser request budget exceeded")
        except (BrokenPipeError, ConnectionResetError, ValueError, TimeoutError) as exc:
            raise FetchError("isolated browser inspection failed or timed out") from exc
        finally:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            await process.wait()
        return list(observations.values())

    async def _send(self, process, data):
        process.stdin.write(json.dumps(data, ensure_ascii=False).encode() + b"\n")
        await process.stdin.drain()

    async def _request(self, process, request, observations):
        reply = {}
        url = None
        try:
            if not isinstance(request, dict) or set(request) != {"url", "method", "type", "body"}:
                raise Blocked("invalid browser request")
            method = request["method"]
            if method not in ("GET", "POST"):
                raise Blocked("unapproved browser method")
            url = public_url(request["url"], require_https=method == "POST")
            resource = request["type"]
            inspect = resource in ("xhr", "fetch")
            if inspect:
                body = observed_body(request["body"]) if method == "POST" else None
                observations.setdefault((method, url), Observation(url, method, body=body))
            if method != "GET":
                raise Blocked("browser writes are disabled")
            response = await self.http.fetch(
                url, max_body=MAX_DOCUMENT, retries=0, redirect_hosts={urlsplit(url).hostname},
            )
            is_json = inspect and (
                "json" in response.headers.get("content-type", "").lower()
                or response.body.lstrip().startswith((b"{", b"["))
            )
            if is_json:
                observations[(method, url)].sample = json_sample(response.json())
            reply = {
                "status": response.status,
                "headers": {key: value for key, value in response.headers.items() if key in FORWARDED_HEADERS},
                "body": response.body.decode("utf-8", errors="replace"),
            }
            if self.audit and (inspect or resource == "document"):
                self.audit.discovery("browser_request", "ok", url=url, resource=resource, method=method,
                                     http_status=response.status, reason="json_observed" if is_json else None)
        except (Blocked, FetchError) as exc:
            if self.audit and url and resource in ("document", "script", "stylesheet", "xhr", "fetch"):
                self.audit.discovery("browser_request", "failed", url=url, error=exc,
                                     resource=resource, method=method)
        await self._send(process, reply)
