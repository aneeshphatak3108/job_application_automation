"""Locate public data reads declared by a careers page and its scripts."""

import json
import re
from urllib.parse import urljoin, urlsplit

from .models import PUBLIC_JOB_STATES, Fields, JobJSON
from .net import public_url

FETCH_URL = re.compile(r'''\b(?:fetch|axios\.get)\s*\(\s*(["'])([^"'\\\s]{1,2048})\1\s*\)''')
GATSBY_CHUNKS = re.compile(r"\bwindow\.___chunkMapping\s*=\s*")


def first_party_url(page_url, value):
    try:
        url = public_url(urljoin(page_url, value), require_https=True)
    except ValueError:
        return None
    if urlsplit(url).netloc == urlsplit(page_url).netloc:
        return url
    return None


def declared_data_urls(page_url, script):
    for match in FETCH_URL.finditer(script):
        target = first_party_url(page_url, match[2])
        if target and re.search(r"\.json$|(?:^|[/_-])(?:jobs?|postings?|openings|vacancies|positions)(?:[/_-]|$)",
                                urlsplit(target).path, re.I):
            yield target


def gatsby_manifest(script):
    if marker := GATSBY_CHUNKS.search(script):
        try:
            chunks, _ = json.JSONDecoder().raw_decode(script, marker.end())
        except (ValueError, RecursionError):
            return None
        if isinstance(chunks, dict):
            return chunks
    return None


def route_scripts(page_url, scripts, chunks):
    """Prefer the chunk for the current route over framework-wide bundles."""
    if chunks:
        app = next((url for url in scripts if re.search(r"/app-[0-9a-f]+\.js$", urlsplit(url).path, re.I)), None)
        route = re.sub(r"[^a-z0-9]+", "-", urlsplit(page_url).path.casefold()).strip("-")
        if app and route:
            component = re.compile(rf"component---src-pages-{re.escape(route)}(?:-index)?-(?:js|jsx|ts|tsx)")
            for key, assets in chunks.items():
                if component.fullmatch(key) and isinstance(assets, list):
                    for asset in assets[:4]:
                        if isinstance(asset, str) and re.fullmatch(r"/?[a-zA-Z0-9._-]+\.m?js", asset):
                            target = first_party_url(app, asset.lstrip("/"))
                            if target:
                                yield target
    yield from scripts


def job_feed_config(page_url, feed_url, employer, data):
    """Recognize a public snapshot with a record count and linked job pages."""
    if not isinstance(data, dict):
        return None
    for prefix, node in (("", data), ("data.", data.get("data"))):
        if not isinstance(node, dict):
            continue
        total_field = next((key for key in ("totalCount", "totalFound", "total") if type(node.get(key)) is int), None)
        if not total_field:
            continue
        for collection in ("jobs", "postings", "positions", "results"):
            rows = node.get(collection)
            if not isinstance(rows, list) or not rows or any(not isinstance(row, dict) for row in rows):
                continue
            status = next((key for key in ("status", "jobStatus", "publicationStatus") if any(key in r for r in rows)), None)
            active = rows
            value = None
            if status:
                observed = PUBLIC_JOB_STATES & {str(row.get(status)).strip().casefold() for row in rows}
                if len(observed) != 1:
                    continue
                value = observed.pop()
                active = [row for row in rows if str(row.get(status)).strip().casefold() == value]
            sample = active[0]
            title = next((key for key in ("title", "jobTitle", "name") if isinstance(sample.get(key), str)), None)
            link = next((key for key in ("jobUrl", "postingUrl", "absolute_url", "url", "applyUrl", "link")
                         if isinstance(sample.get(key), str) and sample[key]), None)
            if not title or not link:
                continue
            try:
                detail_url = public_url(urljoin(page_url, sample[link]), require_https=True)
            except ValueError:
                continue
            location = next((key for key in ("location", "locations", "city")
                             if isinstance(sample.get(key), (str, list))), None)
            return JobJSON(
                listings_url=page_url, feed_url=feed_url, employer=employer,
                detail_host=urlsplit(detail_url).hostname, records=prefix + collection, total=prefix + total_field,
                status=status, public_status=value, fields=Fields(title=title, url=link, location=location),
            )
    return None
