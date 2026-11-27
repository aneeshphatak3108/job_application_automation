"""Board adapters and a limited interpreter for verified public JSON feeds."""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from html import unescape
from html.parser import HTMLParser
from typing import AsyncIterator
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit, urlunsplit
from xml.etree import ElementTree

from pydantic import ValidationError

from .models import (
    PUBLIC_JOB_STATES, Ashby, Avature, Custom, Greenhouse, Job, JobJSON, JobPostingSitemap, JobXML, Lever, Strategy,
    TalentBrewHTML, Workday, company_words,
)
from .net import Blocked, FetchError, PublicHttp, canonical_job_url, public_url

MAX_PAGES = 1200


class PlainText(HTMLParser):
    blocks = {"p", "li", "div", "br", "section", "h1", "h2", "h3", "h4", "tr", "ul", "ol"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.hidden: str | None = None

    def handle_starttag(self, tag, _attrs):
        if tag in {"script", "style", "template"} and not self.hidden:
            self.hidden = tag
        if tag in self.blocks and not self.hidden:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if self.hidden == tag:
            self.hidden = None
        if tag in self.blocks and not self.hidden:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def plain(value):
    if not isinstance(value, str):
        return None
    parser = PlainText()
    try:
        parser.feed(value[:220_000])
        parser.close()
    except (ValueError, AssertionError):
        return None
    return "\n".join(" ".join(line.split()) for line in "".join(parser.parts).splitlines() if line.strip())[:160_000] or None


@dataclass
class Page:
    jobs: list[Job]
    total: int | None = None
    done: bool = False


@dataclass
class Listing:
    jobs: list[Job]
    complete: bool
    issue: str | None = None


def get(value, path):
    if path is None:
        return None
    for key in path.split(".") if path else []:
        if isinstance(value, dict):
            value = value.get(key)
        elif isinstance(value, list) and key.isascii() and key.isdecimal() and len(key) <= 6:
            index = int(key)
            value = value[index] if index < len(value) else None
        else:
            return None
    return value


def records(value):
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise FetchError("expected a list of job records")
    return value


def scalar(value):
    return str(value).strip() or None if type(value) in {str, int} else None


def location(value):
    if isinstance(value, list):
        return ", ".join(filter(None, (scalar(item) for item in value))) or None
    return scalar(value)


def total_count(value, *, required=False):
    if value is None and not required:
        return None
    if type(value) is not int or value < 0:
        raise FetchError("invalid listing total")
    return value


def workday_path(value):
    if not isinstance(value, str) or not re.fullmatch(r"/job/[^?#\\\s]+", value):
        raise ValueError("invalid Workday job path")
    if re.search(r"(?i)(?:^|/)(?:\.|%2e){1,2}(?:/|$)|%2f|%5c", value):
        raise ValueError("unsafe Workday job path")
    return value


def normalized_job(*, base, ref, title, url, requisition=None, place=None, application=None,
                   description=None, **metadata):
    url = public_url(urljoin(base, url)) if isinstance(url, str) and url.strip() else ""
    if not url:
        raise ValueError("missing job URL")
    return Job(
        ref=scalar(ref) or canonical_job_url(url), title=scalar(title) or "", url=url,
        requisition_id=scalar(requisition), location=location(place),
        application_url=public_url(urljoin(base, application)) if isinstance(application, str) and application else None,
        description=plain(description),
        metadata={key: item for key, item in metadata.items() if type(item) in {str, int, bool}},
    )


class Adapter:
    def __init__(self, http: PublicHttp, strategy: Strategy):
        self.http = http
        self.strategy = strategy
        self.config = strategy.config

    async def json(self, url, **kwargs):
        hosts = {urlsplit(url).hostname}
        response = await self.http.fetch(url, accept="application/json", redirect_hosts=hosts, **kwargs)
        return response.json()

    def pages(self) -> AsyncIterator[Page]:
        raise NotImplementedError

    async def get_all_jobs(self, *, verify=False, deadline=240, progress=None) -> Listing:
        seen: dict[str, Job] = {}
        expected = None
        previous_pages: set[frozenset[str]] = set()
        try:
            async with asyncio.timeout(deadline):
                async for number, page in _enumerate(self.pages()):
                    refs = frozenset(job.ref for job in page.jobs)
                    if refs and refs in previous_pages:
                        raise FetchError("repeated listing page")
                    if refs and refs <= seen.keys() and not page.done:
                        raise FetchError("listing pagination made no progress")
                    previous_pages.add(refs)
                    for job in page.jobs:
                        seen.setdefault(job.ref, job)
                    if page.total is not None:
                        if expected is not None and expected != page.total:
                            raise FetchError("listing total changed during pagination")
                        expected = page.total
                    if progress and (number == 1 or number % 5 == 0):
                        progress(number, len(seen), expected)
                    if page.done:
                        if expected is not None and len(seen) != expected:
                            raise FetchError("listing total did not match unique job count")
                        return Listing(list(seen.values()), True)
                    if verify and number == 2:
                        return Listing(list(seen.values()), False, "verification sample")
                    if number >= MAX_PAGES:
                        raise FetchError("listing page budget exceeded")
            raise FetchError("listing ended without a completeness signal")
        except TimeoutError:
            return Listing(list(seen.values()), False, "listing deadline exceeded")
        except (Blocked, FetchError, ValidationError, ValueError, TypeError) as exc:
            issue = str(exc) if isinstance(exc, (FetchError, Blocked)) else "invalid listing record"
            return Listing(list(seen.values()), False, issue)

    async def get_job_details(self, job: Job) -> str:
        if job.description:
            return job.description
        raise FetchError("job description is missing")


async def _enumerate(items):
    number = 0
    async for item in items:
        number += 1
        yield number, item


class WorkdayAdapter(Adapter):
    @property
    def api(self):
        return f"https://{self.config.host}/wday/cxs/{self.config.tenant}/{self.config.site}"

    @property
    def board_url(self):
        prefix = f"/recruiting/{self.config.tenant}" if self.config.host.endswith(".myworkdaysite.com") else ""
        return f"https://{self.config.host}{prefix}/{self.config.site}"

    async def pages(self):
        url = self.api + "/jobs"
        offset = 0
        while True:
            body = {"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": ""}
            data = await self.json(
                url, method="POST", body=body,
                post_policy=lambda destination, payload: destination == url and payload == body,
            )
            total = total_count(get(data, "total"), required=True)
            # Some Workday feeds report a count only for offset zero.
            if offset and total == 0:
                total = None
            jobs = []
            for item in records(get(data, "jobPostings")):
                path = workday_path(item.get("externalPath"))
                fields = item.get("bulletFields", [])
                requisition = next((field for field in fields if isinstance(field, str)), None) if isinstance(fields, list) else None
                jobs.append(normalized_job(
                    base=self.strategy.board.careers_url, ref=path, title=item.get("title"),
                    url=self.board_url + path, requisition=requisition,
                    place=item.get("locationsText"), posted_at=item.get("postedOn"),
                ))
            offset += len(jobs)
            yield Page(jobs, total, not jobs or (total is not None and offset >= total))

    async def get_job_record(self, job):
        return await self.json(self.api + workday_path(job.ref))

    async def get_job_details(self, job):
        data = await self.get_job_record(job)
        result = plain(get(data, "jobPostingInfo.jobDescription"))
        if not result:
            raise FetchError("job description is missing")
        return result


class GreenhouseAdapter(Adapter):
    @property
    def api(self):
        return f"https://boards-api.greenhouse.io/v1/boards/{self.config.board}/jobs"

    async def pages(self):
        data = await self.json(self.api)
        jobs = [
            normalized_job(
                base=self.strategy.board.careers_url, ref=item.get("id"), title=item.get("title"),
                url=item.get("absolute_url"), requisition=item.get("requisition_id"),
                place=get(item, "location.name"), updated_at=item.get("updated_at"),
            ) for item in records(get(data, "jobs"))
        ]
        yield Page(jobs, total_count(get(data, "meta.total")), True)

    async def get_job_record(self, job):
        if not re.fullmatch(r"[0-9]{1,30}", job.ref):
            raise FetchError("invalid Greenhouse job ID")
        return await self.json(f"{self.api}/{job.ref}")

    async def get_job_details(self, job):
        data = await self.get_job_record(job)
        content = get(data, "content")
        # Some boards return entity-encoded HTML.
        result = plain(unescape(content)) if isinstance(content, str) else None
        if not result:
            raise FetchError("job description is missing")
        return result


class LeverAdapter(Adapter):
    @property
    def api(self):
        domain = "api.eu.lever.co" if self.config.region == "eu" else "api.lever.co"
        return f"https://{domain}/v0/postings/{self.config.board}"

    async def pages(self):
        skip = 0
        while True:
            items = records(await self.json(f"{self.api}?mode=json&limit=100&skip={skip}"))
            jobs = [
                normalized_job(
                    base=self.strategy.board.careers_url, ref=item.get("id"), title=item.get("text"),
                    url=item.get("hostedUrl"), application=item.get("applyUrl"),
                    place=get(item, "categories.allLocations") or get(item, "categories.location"),
                    employment_type=get(item, "categories.commitment"),
                    workplace_type=item.get("workplaceType"), posted_at=item.get("createdAt"),
                ) for item in items
            ]
            yield Page(jobs, done=not items)
            skip += len(items)

    async def get_job_details(self, job):
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", job.ref):
            raise FetchError("invalid Lever job ID")
        data = await self.json(f"{self.api}/{job.ref}?mode=json")
        if not isinstance(data, dict):
            raise FetchError("invalid job detail")
        sections = [data.get("descriptionPlain") or data.get("description")]
        for item in data.get("lists") or []:
            if isinstance(item, dict):
                sections.extend((item.get("text"), item.get("content")))
        sections.append(data.get("additionalPlain") or data.get("additional"))
        result = plain("\n".join(section for section in sections if isinstance(section, str)))
        if not result:
            raise FetchError("job description is missing")
        return result


class AshbyAdapter(Adapter):
    async def pages(self):
        data = await self.json(f"https://api.ashbyhq.com/posting-api/job-board/{self.config.board}")
        base = self.strategy.board.careers_url
        jobs = []
        for item in records(get(data, "jobs")):
            if item.get("isListed") is False:
                continue
            locations = [item.get("location")]
            locations.extend(part.get("location") for part in item.get("secondaryLocations") or [] if isinstance(part, dict))
            jobs.append(normalized_job(
                base=base, ref=item.get("id"), title=item.get("title"), url=item.get("jobUrl"),
                application=item.get("applyUrl"), place=locations,
                description=item.get("descriptionPlain") or item.get("descriptionHtml"),
                posted_at=item.get("publishedAt"), workplace_type=item.get("workplaceType"),
                employment_type=item.get("employmentType"), remote=item.get("isRemote"),
            ))
        yield Page(jobs, done=True)


def detail_url(config: Custom, ref: str):
    if not config.detail or not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", ref):
        raise FetchError("invalid custom detail reference")
    return config.detail.url_template.replace("{id}", quote(ref, safe=""))


class CustomAdapter(Adapter):
    def __init__(self, http, strategy, approved_post):
        super().__init__(http, strategy)
        if self.config.method == "POST" and approved_post != strategy.digest:
            raise Blocked("custom POST strategy requires explicit review")

    async def pages(self):
        config = self.config
        pagination = config.pagination
        position = pagination.start if pagination else None
        if pagination and pagination.mode == "cursor":
            position = None
        cursors = set()
        seen = 0
        while True:
            url, body = request_page(config, position)
            policy = (lambda destination, payload: destination == url and payload == body)
            data = await self.json(url, method=config.method, body=body, post_policy=policy)
            items = records(get(data, config.records))
            fields = config.fields
            jobs = [
                normalized_job(
                    base=self.strategy.board.careers_url, ref=get(item, fields.id), title=get(item, fields.title),
                    url=get(item, fields.url), requisition=get(item, fields.requisition),
                    place=get(item, fields.location), application=get(item, fields.application_url),
                    description=get(item, fields.description), posted_at=get(item, fields.posted_at),
                ) for item in items
            ]
            if config.detail and any(not scalar(get(item, fields.id)) for item in items):
                raise FetchError("missing job ID for custom detail endpoint")
            seen += len(jobs)
            total = total_count(get(data, pagination.total), required=True) if pagination and pagination.total is not None else None
            done = not pagination or not jobs or (total is not None and seen >= total)
            if pagination and pagination.mode == "cursor":
                cursor = get(data, pagination.next_cursor)
                if cursor is not None and (not isinstance(cursor, str) or len(cursor) > 512 or cursor.startswith(("http:", "https:"))):
                    raise FetchError("invalid pagination cursor")
                if cursor and cursor in cursors:
                    raise FetchError("repeated pagination cursor")
                if cursor:
                    cursors.add(cursor)
                done = not cursor
                position = cursor
            yield Page(jobs, total, done)
            if pagination and pagination.mode == "offset":
                position += len(items)
            if pagination and pagination.mode == "page":
                position += 1

    async def get_job_details(self, job):
        if self.config.detail:
            data = await self.json(detail_url(self.config, job.ref))
            result = plain(get(data, self.config.detail.description))
            if not result:
                raise FetchError("job description is missing")
            return result
        return await super().get_job_details(job)


def request_page(config: Custom, position):
    parsed = urlsplit(config.url)
    params = dict(parse_qsl(parsed.query, keep_blank_values=True))
    body = dict(config.body) if config.body is not None else None
    if config.pagination:
        pagination = config.pagination
        target = body if body is not None else params
        target.pop(pagination.parameter, None)
        if position is not None:
            target[pagination.parameter] = position
        if pagination.limit_parameter:
            target[pagination.limit_parameter] = pagination.size
    url = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(params), ""))
    return url, body


def avature_asset(value):
    try:
        host = urlsplit(value).hostname or ""
    except ValueError:
        return False
    return host.endswith((".avacdn.net", ".avature.net"))


class AvatureMarkup(HTMLParser):
    void = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self, body):
        super().__init__()
        self.links = []
        self.jobs = []
        self.description = []
        self.total = None
        self.total_capped = False
        self.next_disabled = False
        self.vendor_assets = False
        self.tags = []
        self.article = None
        self.detail = None
        self.capture = None
        self.feed(body)
        self.close()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = set((attrs.get("class") or "").split())
        if tag in {"link", "script"} and avature_asset(attrs.get("href") or attrs.get("src") or ""):
            self.vendor_assets = True
        if tag not in self.void:
            self.tags.append(tag)
        depth = len(self.tags)
        if tag == "article" and "article--result" in classes:
            self.article = depth, {}
        if tag == "article" and "article--details" in classes:
            self.detail = depth
        label = attrs.get("aria-label") or ""
        if "list-controls__text__legend" in classes:
            count = re.fullmatch(r"([0-9][0-9,]{0,14})(\+)? results?", label, re.I)
            if count:
                self.total = int(count[1].replace(",", ""))
                self.total_capped = bool(count[2])
        if re.search(r"\bnext\s+page\b", label, re.I) and attrs.get("aria-disabled") == "true":
            self.next_disabled = True
        if tag == "a" and (href := attrs.get("href")):
            self.links.append(href)
            if self.article and "url" not in self.article[1] and re.search(r"/JobDetail/", href, re.I):
                self.article[1]["url"] = href
                self.capture = depth, "title", []
        if self.article and "list-item-location" in classes:
            self.capture = depth, "location", []
        if not self.capture and ("field--rich-text" in classes or (
            self.detail and "tf_replaceFieldVideoTokens" in classes
        )):
            self.capture = depth, "description", []
        if self.capture and self.capture[1] == "description" and tag in PlainText.blocks:
            self.capture[2].append("\n")

    def handle_endtag(self, tag):
        if tag not in self.tags:
            return
        depth = len(self.tags) - self.tags[::-1].index(tag)
        if self.capture:
            start, field, parts = self.capture
            if depth <= start:
                value = "".join(parts).strip()
                if field == "description":
                    self.description.append(value)
                elif self.article:
                    self.article[1][field] = value
                self.capture = None
            elif field == "description" and tag in PlainText.blocks:
                parts.append("\n")
        if self.article and tag == "article" and depth <= self.article[0]:
            self.jobs.append(self.article[1])
            self.article = None
        if self.detail and depth <= self.detail:
            self.detail = None
        del self.tags[depth - 1:]

    def handle_data(self, data):
        if self.capture and not {"script", "style", "template"}.intersection(self.tags):
            self.capture[2].append(data)


class AvatureAdapter(Adapter):
    @property
    def portal(self):
        return urlsplit(self.config.listings_url).path.rsplit("/", 1)[0]

    def detail_ref(self, url):
        parsed = urlsplit(url)
        if parsed.netloc != urlsplit(self.config.listings_url).netloc:
            return None
        match = re.fullmatch(re.escape(self.portal) + r"/JobDetail/(?:[^/]+/)?([0-9]+)/?", parsed.path, re.I)
        return match[1] if match else None

    async def html(self, url):
        response = await self.http.fetch(
            url, accept="text/html", redirect_hosts={urlsplit(self.config.listings_url).hostname},
        )
        return response.url, AvatureMarkup(response.body.decode("utf-8", errors="replace"))

    async def pages(self):
        url = self.config.listings_url
        listing = urlsplit(url)
        offset = 0
        page_size = None
        while True:
            final_url, markup = await self.html(url)
            if urlsplit(final_url).path.rstrip("/").casefold() != listing.path.casefold():
                raise FetchError("Avature redirected outside the verified listings page")
            if markup.total is None:
                raise FetchError("Avature listing count is missing")
            if not listing.hostname.endswith(".avature.net") and not markup.vendor_assets:
                raise FetchError("branded Avature listing no longer identifies its template")
            jobs = []
            for item in markup.jobs:
                detail = public_url(urljoin(final_url, item.get("url", "")), require_https=True)
                ref = self.detail_ref(detail)
                if not ref:
                    raise FetchError("invalid Avature job detail link")
                jobs.append(normalized_job(base=final_url, ref=ref, title=item.get("title"),
                                           url=detail, place=item.get("location")))
            end = offset + len(jobs)
            next_url = self.next_page(final_url, markup.links, end, len(jobs)) if jobs else None
            if markup.total_capped:
                terminal = markup.next_disabled or (page_size is not None and 0 < len(jobs) < page_size)
                done = end > markup.total and not next_url and terminal
            else:
                done = end >= markup.total
            yield Page(jobs, None if markup.total_capped else markup.total, done)
            if done:
                return
            if not jobs:
                raise FetchError("empty Avature page before the end of listings")
            if not next_url:
                raise FetchError("Avature next page link is missing")
            url, offset, page_size = next_url, end, len(jobs)

    @staticmethod
    def next_page(current_url, links, offset, size):
        current = urlsplit(current_url)
        for link in links:
            target = urlsplit(urljoin(current_url, link))
            if (target.scheme, target.netloc, target.path.rstrip("/").casefold()) != (
                "https", current.netloc, current.path.rstrip("/").casefold(),
            ):
                continue
            pairs = parse_qsl(target.query, keep_blank_values=True)
            for prefix in ("job", "folder"):
                expected = {(prefix + "Offset", str(offset)), (prefix + "RecordsPerPage", str(size))}
                if len(pairs) == len(expected) and set(pairs) == expected:
                    return public_url(target.geturl(), require_https=True)
        return None

    async def get_job_details(self, job):
        if self.detail_ref(job.url) != job.ref:
            raise FetchError("invalid Avature job detail link")
        final_url, markup = await self.html(job.url)
        if self.detail_ref(final_url) != job.ref:
            raise FetchError("Avature redirected outside the verified job detail")
        description = "\n".join(part for part in markup.description if part)[:160_000]
        if not description:
            raise FetchError("job description is missing")
        return description


JOB_URL_ID = r"[0-9]{1,18}|[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}"
JOB_TOTAL_TEXT = re.compile(
    r"\b(?:displaying|showing)\s+(?:[\d,]+\s+(?:to|[–-])\s+)?[\d,]+\s+of\s+([\d,]+)"
    r"\s+(?:(?:matching|open)\s+)?(?:jobs?|positions?|roles?|results?)\b", re.I,
)


def advertised_xml_href(attrs):
    media_type = (attrs.get("type") or "").split(";", 1)[0].strip().lower()
    if "alternate" in (attrs.get("rel") or "").lower().split() and media_type in {
        "application/rss+xml", "application/atom+xml", "application/xml", "text/xml",
    }:
        return attrs.get("href")
    return None


def public_xml(body):
    try:
        source = body.decode("utf-8-sig")
        if "\x00" in source or re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", source, re.I):
            raise FetchError("XML contains unsupported declarations or encoding")
        return ElementTree.fromstring(source)
    except (UnicodeError, ElementTree.ParseError) as exc:
        raise FetchError("invalid XML response") from exc


def jobposting_ref(listings_url, job_url):
    listing, parsed = urlsplit(listings_url), urlsplit(urljoin(listings_url, job_url))
    if parsed.scheme != "https" or listing.netloc != parsed.netloc or parsed.query:
        return None
    prefix = listing.path.rstrip("/")
    match = re.fullmatch(re.escape(prefix) + rf"/((?i:{JOB_URL_ID}))(?:/[^/]+)?/?", parsed.path)
    if match and not re.search(r"(?i)%2e|%2f|%5c|/\.\.?(?:/|$)", parsed.path):
        return match[1].lower()
    return None


def jobposting_entities(value):
    if isinstance(value, list):
        for item in value:
            yield from jobposting_entities(item)
    elif isinstance(value, dict):
        types = value.get("@type", [])
        if types == "JobPosting" or isinstance(types, list) and "JobPosting" in types:
            yield value
        graph = value.get("@graph")
        if isinstance(graph, list):
            yield from jobposting_entities(graph)


class JobPostingMarkup(HTMLParser):
    def __init__(self, body):
        super().__init__()
        self.links = []
        self.xml_feeds = []
        self.totals: set[int] = set()
        self.postings = []
        self.script = None
        self.hidden = None
        self.text_tail = ""
        self.feed(body)
        self.close()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "a" and attrs.get("href"):
            self.links.append(attrs["href"])
        if tag == "link" and (href := advertised_xml_href(attrs)):
            self.xml_feeds.append(href)
        if tag in {"script", "style", "template"} and self.hidden is None:
            self.hidden = tag
        value = attrs.get("data-total-jobs") or ""
        if self.hidden is None and re.fullmatch(r"[0-9]{1,8}", value):
            self.totals.add(int(value))
        if tag == "script" and (attrs.get("type") or "").strip().lower() == "application/ld+json":
            self.script = []

    def handle_data(self, data):
        if self.script is not None:
            self.script.append(data)
        if self.hidden is None:
            text = f"{self.text_tail} {data}"
            for match in JOB_TOTAL_TEXT.finditer(text):
                total = match[1].replace(",", "")
                if re.fullmatch(r"[0-9]{1,8}", total):
                    self.totals.add(int(total))
            self.text_tail = text[-160:]

    def handle_endtag(self, tag):
        if self.hidden == tag:
            self.hidden = None
        if tag == "script" and self.script is not None:
            try:
                self.postings.extend(jobposting_entities(json.loads("".join(self.script))))
            except (ValueError, RecursionError):
                pass
            self.script = None


def talentbrew_results(attrs):
    return attrs.get("id") == "search-results" and (attrs.get("data-ajax-url") or "").endswith("/search-jobs/results")


class TalentBrewMarkup(HTMLParser):
    def __init__(self, body):
        super().__init__()
        self.results = None
        self.section_depth = 0
        self.current_job = None
        self.location_text = None
        self.jobs = []
        self.next_links = []
        self.feed(body)
        self.close()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = (attrs.get("class") or "").split()
        if tag == "section":
            if talentbrew_results(attrs):
                self.results = attrs
                self.section_depth = 1
            elif self.section_depth:
                self.section_depth += 1
        if not self.section_depth:
            return
        if tag == "a" and (link := attrs.get("href")):
            if "next" in classes or "next" in (attrs.get("rel") or "").split():
                self.next_links.append(link)
            elif attrs.get("data-job-id") and attrs.get("data-title"):
                self.current_job = {"url": link, "title": attrs["data-title"], "location": []}
        elif tag == "span" and self.current_job and "job-location" in classes:
            self.location_text = self.current_job["location"]

    def handle_endtag(self, tag):
        if tag == "section" and self.section_depth:
            self.section_depth -= 1
        if tag == "span":
            self.location_text = None
        if tag == "a" and self.current_job:
            self.jobs.append(self.current_job)
            self.current_job = None
            self.location_text = None

    def handle_data(self, data):
        if self.location_text is not None:
            self.location_text.append(data)


def talentbrew_ref(url):
    match = re.fullmatch(r"/(?:[a-z]{2}(?:-[a-z]{2})?/)?job/[^/]+/[^/]+/\d{1,12}/(\d{1,24})/?",
                         urlsplit(url).path, re.I | re.ASCII)
    return match[1] if match else None


class TalentBrewHTMLAdapter(Adapter):
    async def html(self, url):
        host = urlsplit(self.config.listings_url).hostname
        return await self.http.fetch(url, accept="text/html", redirect_hosts={host})

    def next_page(self, current_url, links, page):
        base = urlsplit(self.config.listings_url)
        for link in links:
            target = urlsplit(urljoin(current_url, link))
            if target.scheme != "https" or target.netloc != base.netloc:
                continue
            path, separator, legacy_query = target.path.partition("&")
            if path.rstrip("/") not in {base.path.rstrip("/"), "/search-jobs"}:
                continue
            if separator and target.query:
                continue
            if parse_qsl(legacy_query if separator else target.query, keep_blank_values=True) == [("p", str(page))]:
                # The template can publish a root-relative path with an '&p=' suffix.
                # Keep the verified locale path and use only the published page number.
                return base._replace(query=urlencode({"p": page})).geturl()
        return None

    async def pages(self):
        url = self.config.listings_url
        path = urlsplit(url).path.rstrip("/")
        current = 1
        while True:
            response = await self.html(url)
            if urlsplit(response.url).path.rstrip("/") != path:
                raise FetchError("TalentBrew redirected outside the verified listings page")
            page = TalentBrewMarkup(response.body.decode("utf-8", errors="replace"))
            keys = ("data-current-page", "data-total-pages", "data-total-job-results", "data-records-per-page")
            values = [(page.results or {}).get(key) or "" for key in keys]
            if any(not re.fullmatch(r"[0-9]{1,8}", value) for value in values):
                raise FetchError("TalentBrew pagination data is missing")
            number, last, total, page_size = map(int, values)
            if not page_size or number != current or max(last, 1) != max(1, (total + page_size - 1) // page_size):
                raise FetchError("TalentBrew pagination data is inconsistent")
            jobs = []
            for item in page.jobs:
                detail = public_url(urljoin(response.url, item["url"]), require_https=True)
                if urlsplit(detail).netloc != urlsplit(self.config.listings_url).netloc or not (ref := talentbrew_ref(detail)):
                    raise FetchError("TalentBrew published an invalid job URL")
                jobs.append(normalized_job(base=response.url, ref=ref, title=item["title"], url=detail,
                                           place=" ".join("".join(item["location"]).split())))
            done = current >= last
            if len(jobs) != min(page_size, max(0, total - (current - 1) * page_size)):
                raise FetchError("TalentBrew page did not contain the expected number of jobs")
            next_url = None if done else self.next_page(response.url, page.next_links, current + 1)
            if not done and not next_url:
                raise FetchError("TalentBrew next-page link is missing")
            yield Page(jobs, total, done)
            if done:
                return
            url = next_url
            current += 1

    async def get_job_details(self, job):
        response = await self.html(job.url)
        if talentbrew_ref(response.url) != job.ref:
            raise FetchError("TalentBrew redirected outside the verified job")
        markup = JobPostingMarkup(response.body.decode("utf-8", errors="replace"))
        expected = company_words(self.config.employer)
        for posting in markup.postings:
            name = get(posting, "hiringOrganization.name")
            title = posting.get("title")
            if not expected or not isinstance(name, str) or company_words(name) != expected:
                continue
            if not isinstance(title, str) or re.findall(r"\w+", title.casefold()) != re.findall(r"\w+", job.title.casefold()):
                continue
            if description := plain(posting.get("description")):
                return description
        raise FetchError("TalentBrew job details did not match the verified employer and listing title")


class JobPostingMicrodata(HTMLParser):
    """Read identity and description from inline Schema.org JobPosting microdata."""

    void_tags = set("area base br col embed hr img input link meta param source track wbr".split())

    def __init__(self, body):
        super().__init__()
        self.frames = []
        self.current = None
        self.postings = []
        self.feed(body)
        self.close()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        prop = (attrs.get("itemprop") or "").split()
        scope = None
        field = None
        if self.current is None and tag not in self.void_tags and "itemscope" in attrs and any(
            item in {"https://schema.org/JobPosting", "http://schema.org/JobPosting"}
            for item in (attrs.get("itemtype") or "").split()
        ):
            self.current = {"title": [], "description": [], "employer": []}
            scope = "job"
        if self.current is not None:
            if "hiringOrganization" in prop and "itemscope" in attrs:
                scope = "employer"
            elif "name" in prop and any(frame[1] == "employer" for frame in self.frames):
                field = "employer"
            elif "title" in prop:
                field = "title"
            elif "description" in prop:
                field = "description"
            if field and attrs.get("content"):
                self.current[field].append(attrs["content"])
            if tag in PlainText.blocks:
                self.handle_data("\n")
        if tag not in self.void_tags:
            self.frames.append((tag, scope, field))

    def handle_endtag(self, tag):
        for index in range(len(self.frames) - 1, -1, -1):
            if self.frames[index][0] != tag:
                continue
            if self.current is not None and any(frame[1] == "job" for frame in self.frames[index:]):
                self.postings.append({
                    "title": "".join(self.current["title"]),
                    "description": "".join(self.current["description"]),
                    "hiringOrganization": {"name": "".join(self.current["employer"])},
                })
                self.current = None
            del self.frames[index:]
            if tag in PlainText.blocks:
                self.handle_data("\n")
            return

    def handle_data(self, data):
        if self.current is None or any(tag in {"script", "style", "template"} for tag, _, _ in self.frames):
            return
        for _, _, field in reversed(self.frames):
            if field:
                self.current[field].append(data)
                return


class JobJSONAdapter(Adapter):
    async def pages(self):
        config = self.config
        data = await self.json(config.feed_url)
        rows = records(get(data, config.records))
        total = total_count(get(data, config.total), required=True)
        jobs = []
        rejected = 0
        observed_statuses = set()
        for row in rows:
            if config.status:
                status = str(get(row, config.status)).strip().casefold()
                observed_statuses.add(status)
                if status != config.public_status:
                    continue
            try:
                fields = config.fields
                raw_url = get(row, fields.url)
                url = public_url(urljoin(config.listings_url, raw_url), require_https=True) if raw_url else ""
                if urlsplit(url).hostname != config.detail_host:
                    raise Blocked("job URL is outside the verified detail host")
                jobs.append(normalized_job(
                    base=config.listings_url, ref=get(row, fields.id), title=get(row, fields.title), url=url,
                    requisition=get(row, fields.requisition), place=get(row, fields.location),
                    posted_at=get(row, fields.posted_at),
                ))
            except (ValueError, TypeError):
                rejected += 1
        issue = None
        if len(rows) != total:
            issue = "JSON feed count does not match its published total"
        elif PUBLIC_JOB_STATES & (observed_statuses - {config.public_status}):
            issue = "JSON feed contains a new public job status"
        elif rejected:
            issue = "JSON feed contains invalid public job records"
        elif len(jobs) != len({job.ref for job in jobs}) or len(jobs) != len({canonical_job_url(job.url) for job in jobs}):
            issue = "JSON feed contains duplicate jobs"
        elif rows and not jobs and config.status:
            issue = "JSON feed no longer confirms any public postings"
        yield Page(jobs, len(jobs), issue is None)
        if issue:
            raise FetchError(issue)

    async def get_job_details(self, job):
        config = self.config
        response = await self.http.fetch(job.url, accept="text/html", redirect_hosts={config.detail_host})
        if canonical_job_url(response.url) != canonical_job_url(job.url):
            raise FetchError("job detail redirected away from the verified posting")
        html = response.body.decode("utf-8", errors="replace")
        employer = company_words(config.employer)
        for posting in (*JobPostingMarkup(html).postings, *JobPostingMicrodata(html).postings):
            name = get(posting, "hiringOrganization.name")
            title = posting.get("title")
            if not isinstance(name, str) or company_words(name) != employer or not isinstance(title, str):
                continue
            if re.findall(r"\w+", title.casefold()) != re.findall(r"\w+", job.title.casefold()):
                continue
            if url := posting.get("url"):
                try:
                    matches = isinstance(url, str) and canonical_job_url(urljoin(response.url, url)) == canonical_job_url(job.url)
                except ValueError:
                    matches = False
                if not matches:
                    continue
            if description := plain(posting.get("description")):
                return description
        raise FetchError("no structured job detail matched the employer and listing title")


class JobXMLAdapter(Adapter):
    async def pages(self):
        listing_url = self.config.listings_url
        hosts = {urlsplit(listing_url).hostname}
        listing = await self.http.fetch(listing_url, accept="text/html", redirect_hosts=hosts)
        if listing.url != listing_url:
            raise FetchError("job listings redirected outside the verified page")
        markup = JobPostingMarkup(listing.body.decode("utf-8", errors="replace"))
        if self.config.feed_url not in self.public_links(markup.xml_feeds):
            raise FetchError("job listings no longer advertise this XML feed")

        response = await self.http.fetch(self.config.feed_url, accept="application/xml,text/xml", redirect_hosts=hosts)
        root = public_xml(response.body)
        if root.tag != "source":
            raise FetchError("unrecognized XML job feed format")

        employer = company_words(self.config.employer)
        jobs = []
        rejected = 0
        for record in root.iterfind("job"):
            try:
                jobs.append(self.read_job(record, employer))
            except (ValueError, FetchError):
                rejected += 1

        links = {canonical_job_url(link) for link in self.public_links(markup.links)}
        linked_ids = {ref for link in links if (ref := jobposting_ref(listing_url, link))}
        feed_urls = {canonical_job_url(job.url) for job in jobs}
        feed_ids = {ref for url in feed_urls if (ref := jobposting_ref(listing_url, url))}
        total = next(iter(markup.totals)) if len(markup.totals) == 1 else None
        issue = None
        if rejected:
            issue = "XML feed contains invalid jobs or jobs from a different employer"
        elif len(jobs) != len(feed_urls) or len(jobs) != len({job.ref for job in jobs}):
            issue = "XML feed contains duplicate jobs"
        elif (jobs and not (links & feed_urls or linked_ids & feed_ids)) or not linked_ids <= feed_ids:
            issue = "XML feed does not cover the jobs linked from the official listings"
        elif total is None:
            issue = "XML feed completeness could not be checked against a published job total"
        elif len(jobs) != total:
            issue = "XML feed count does not match the published job total"

        yield Page(jobs, total, issue is None)
        if issue:
            raise FetchError(issue)

    def public_links(self, links):
        host = urlsplit(self.config.listings_url).netloc
        for link in links:
            try:
                url = public_url(urljoin(self.config.listings_url, link), require_https=True)
            except (Blocked, ValueError):
                continue
            if urlsplit(url).netloc == host:
                yield url

    def read_job(self, record, employer):
        name = record.findtext("company", "")
        if not employer or company_words(name) != employer:
            raise FetchError("XML job employer does not match the official listings")
        raw_url = scalar(record.findtext("url"))
        url = next(self.public_links([raw_url]), None) if raw_url else None
        if url is None:
            raise FetchError("XML job URL is missing or outside the verified listings host")
        ref = jobposting_ref(self.config.listings_url, canonical_job_url(url)) or scalar(record.findtext("referencenumber"))
        place = list(dict.fromkeys(filter(None, (scalar(record.findtext(tag)) for tag in ("city", "state", "country")))))
        job = normalized_job(
            base=self.config.listings_url, ref=ref, title=record.findtext("title"), url=url,
            requisition=record.findtext("requisitionid"), place=place, description=record.findtext("description"),
            posted_at=record.findtext("date"), employment_type=record.findtext("jobtype"),
            workplace_type=record.findtext("remotetype"),
        )
        if not job.description:
            raise FetchError("XML job description is missing")
        return job


class JobPostingSitemapAdapter(Adapter):
    async def fetch_document(self, url, accept):
        return await self.http.fetch(
            url, accept=accept, redirect_hosts={urlsplit(self.config.listings_url).hostname},
        )

    async def posting_urls(self):
        pending = [self.config.sitemap_url]
        visited = set()
        urls = {}
        host = urlsplit(self.config.listings_url).netloc
        namespace = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
        while pending:
            url = pending.pop()
            if url in visited:
                continue
            if len(visited) >= 16:
                raise FetchError("job sitemap index exceeds its verification limit")
            visited.add(url)
            response = await self.fetch_document(url, "application/xml,text/xml")
            root = public_xml(response.body)
            if root.tag == namespace + "sitemapindex":
                for node in root.findall(f"{namespace}sitemap/{namespace}loc"):
                    target = public_url((node.text or "").strip(), require_https=True)
                    if urlsplit(target).netloc != host:
                        raise FetchError("job sitemap index links outside the verified host")
                    pending.append(target)
            elif root.tag == namespace + "urlset":
                for node in root.findall(f"{namespace}url/{namespace}loc"):
                    target = (node.text or "").strip()
                    if ref := jobposting_ref(self.config.listings_url, target):
                        urls.setdefault(ref, public_url(target, require_https=True))
            else:
                raise FetchError("unrecognized job sitemap format")
        return urls

    async def pages(self):
        urls = await self.posting_urls()
        page = await self.fetch_document(self.config.listings_url, "text/html")
        if urlsplit(page.url).path.rstrip("/") != urlsplit(self.config.listings_url).path.rstrip("/"):
            raise FetchError("job listings redirected outside the verified page")
        listing_html = JobPostingMarkup(page.body.decode("utf-8", errors="replace"))
        linked = {
            ref for link in listing_html.links
            if (ref := jobposting_ref(self.config.listings_url, link))
        }
        if not linked or not linked <= urls.keys():
            raise FetchError("job sitemap does not cover the published listing links")

        candidates = sorted(urls.items(), key=lambda item: item[0] not in linked)
        total = len(candidates)
        failed = 0
        for offset in range(0, total, 8):
            sample = candidates[offset:offset + 8]
            results = await asyncio.gather(*(self.read_posting(ref, url) for ref, url in sample))
            jobs = [job for job in results if job]
            failed += len(sample) - len(jobs)
            yield Page(jobs, total, offset + len(sample) == total and failed == 0)
        if failed:
            raise FetchError(f"{failed} job sitemap entries could not be verified")

    async def read_posting(self, ref, url):
        try:
            response = await self.fetch_document(url, "text/html")
            if jobposting_ref(self.config.listings_url, response.url) != ref:
                raise FetchError("job detail redirected outside the listing")
            markup = JobPostingMarkup(response.body.decode("utf-8", errors="replace"))
            for posting in markup.postings:
                name = get(posting, "hiringOrganization.name")
                employer = company_words(self.config.employer)
                if not employer or not isinstance(name, str) or company_words(name) != employer:
                    continue
                canonical = posting.get("url") or response.url
                if not isinstance(canonical, str) or jobposting_ref(self.config.listings_url, canonical) != ref:
                    continue
                job = normalized_job(
                    base=response.url, ref=ref, title=posting.get("title"), url=canonical,
                    place=self.posting_location(posting.get("jobLocation")), description=posting.get("description"),
                    posted_at=posting.get("datePosted"), employment_type=posting.get("employmentType"),
                    workplace_type=posting.get("jobLocationType"),
                )
                if job.description:
                    return job
        except (Blocked, FetchError, ValueError):
            pass
        return None

    @staticmethod
    def posting_location(places):
        if not isinstance(places, list):
            places = [places]
        names = []
        for place in places:
            name = scalar(get(place, "name")) or scalar(get(place, "address.name"))
            if not name:
                parts = [scalar(get(place, f"address.{field}"))
                         for field in ("addressLocality", "addressRegion", "addressCountry")]
                name = ", ".join(part for part in parts if part)
            if name and name not in names:
                names.append(name)
        return names


ADAPTERS = {
    Workday: WorkdayAdapter, Greenhouse: GreenhouseAdapter,
    Lever: LeverAdapter, Ashby: AshbyAdapter, Avature: AvatureAdapter,
    TalentBrewHTML: TalentBrewHTMLAdapter,
    JobJSON: JobJSONAdapter, JobXML: JobXMLAdapter, JobPostingSitemap: JobPostingSitemapAdapter,
}


def adapter_for(http, strategy, *, approved_post=None):
    strategy = Strategy.model_validate(strategy.model_dump(mode="json"))
    if isinstance(strategy.config, Custom):
        return CustomAdapter(http, strategy, approved_post)
    return ADAPTERS[type(strategy.config)](http, strategy)
