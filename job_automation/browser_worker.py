"""Playwright worker executed inside an offline bubblewrap namespace."""

import asyncio
import json
import os
import sys

sys.path.extend(sys.argv[1:])
from playwright.async_api import Error, async_playwright


def send(value):
    print(json.dumps(value, separators=(",", ":")), flush=True)


async def inspect(url):
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            executable_path=os.environ.get("BROWSER_EXECUTABLE"), args=["--disable-dev-shm-usage"],
        )
        context = await browser.new_context(
            service_workers="block", accept_downloads=False, java_script_enabled=True,
        )
        lock = asyncio.Lock()

        async def route_request(route):
            request = route.request
            if request.resource_type not in {"document", "stylesheet", "script", "xhr", "fetch"}:
                await route.abort()
                return
            try:
                async with lock:
                    body = request.post_data if request.method == "POST" else None
                    send({
                        "url": request.url, "method": request.method, "type": request.resource_type,
                        "body": body if body and len(body) <= 2048 else None,
                    })
                    line = await asyncio.to_thread(sys.stdin.buffer.readline, 7_000_000)
                    if not line:
                        await route.abort()
                        return
                    result = json.loads(line)
                if "headers" in result:
                    await route.fulfill(
                        status=result["status"], headers=result["headers"], body=result["body"],
                    )
                else:
                    await route.abort()
            except (Error, ValueError):
                await route.abort()

        await context.route("**/*", route_request)
        page = await context.new_page()
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=16_000)
            await asyncio.sleep(2)
        except Error:
            pass
        finally:
            await context.close()
            await browser.close()
            send({"done": True})


if __name__ == "__main__":
    start = json.loads(sys.stdin.readline(4096))
    asyncio.run(inspect(start["url"]))
