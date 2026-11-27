"""Company identity evidence, job-board detection, and strategy verification."""

from __future__ import annotations

import asyncio
import re
from collections import deque
from dataclasses import asdict, dataclass
from html import unescape
from html.parser import HTMLParser
from itertools import islice
from typing import Literal
from urllib.parse import parse_qsl, urljoin, urlsplit

import tldextract
from pydantic import Field, ValidationError

from .adapters import (
    JobPostingMarkup, adapter_for, advertised_xml_href, avature_asset, detail_url, get, jobposting_ref, plain,
    talentbrew_results,
)
from .browser import Browser, Observation
from .harness import AgentError, Audit, Harness, Tool
from .models import (
    Ashby, Avature, Board, Company, Custom, Greenhouse, JobJSON, JobPostingSitemap, JobXML, Lever, Model,
    Strategy, StrategyStatus, TalentBrewHTML, Workday, company_words,
)
from .net import Blocked, FetchError, RobotsAccessDenied, endpoint, public_url
from .site_data import declared_data_urls, first_party_url, gatsby_manifest, job_feed_config, route_scripts

EXTRACT = tldextract.TLDExtract(cache_dir=None, suffix_list_urls=(), include_psl_private_domains=True)
PAGE_LIMIT = 3_000_000


class PageLinks(HTMLParser):
    def __init__(self, url):
        super().__init__()
        self.url = url
        self.links: dict[str, None] = {}
        self.ats_links: dict[str, None] = {}
        self.xml_feeds: dict[str, None] = {}
        self.scripts: dict[str, None] = {}
        self.data_urls: dict[str, None] = {}
        self.chunks = None
        self.avature_assets = False
        self.talentbrew_layout = False
        self.title = ""
        self.in_title = False
        self.in_script = False

    def handle_starttag(self, tag, attrs):
        if tag == "section" and not self.talentbrew_layout:
            self.talentbrew_layout = talentbrew_results(dict(attrs))
        if tag in {"link", "script"} and not self.avature_assets:
            attributes = dict(attrs)
            self.avature_assets = avature_asset(attributes.get("href") or attributes.get("src") or "")
        if tag == "title":
            self.in_title = True
        if tag == "script":
            self.in_script = True
        if tag == "link":
            attributes = dict(attrs)
            if len(self.xml_feeds) < 3 and (href := advertised_xml_href(attributes)):
                try:
                    url = public_url(urljoin(self.url, href), require_https=True)
                except (Blocked, ValueError):
                    return
                if urlsplit(url).netloc == urlsplit(self.url).netloc:
                    self.xml_feeds[url] = None
            rel = (attributes.get("rel") or "").lower().split()
            if "modulepreload" in rel or ("preload" in rel and attributes.get("as") == "script"):
                self.add_script(attributes.get("href"))
            return
        relevant = {"a": "href", "iframe": "src", "script": "src"}
        if tag not in relevant:
            return
        link = dict(attrs).get(relevant[tag])
        if link:
            if tag == "script":
                self.add_script(link)
            try:
                url = public_url(urljoin(self.url, link))
                if len(self.links) < 300:
                    self.links[url] = None
                if len(self.ats_links) < 24 and detect(url):
                    self.ats_links[url] = None
            except Blocked:
                pass

    def add_script(self, value):
        if value and len(self.scripts) < 16 and (url := first_party_url(self.url, value)):
            self.scripts[url] = None

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False
        if tag == "script":
            self.in_script = False

    def handle_data(self, data):
        if self.in_title:
            self.title = (self.title + data)[:300]
        if self.in_script:
            if self.chunks is None:
                self.chunks = gatsby_manifest(data)
            for url in declared_data_urls(self.url, data):
                if len(self.data_urls) >= 4:
                    break
                self.data_urls[url] = None
        if self.in_script and len(self.ats_links) < 24:
            for match in re.finditer(r"""https?://[^\s"'<>\\]+""", data):
                try:
                    url = public_url(match[0])
                except Blocked:
                    continue
                if detect(url):
                    self.ats_links[url] = None
                    if len(self.ats_links) >= 24:
                        break


class UrlArgs(Model):
    url: str = Field(min_length=1, max_length=2048)


class SearchArgs(Model):
    query: str = Field(min_length=2, max_length=240)


class ATSHint(Model):
    platform: Literal["greenhouse", "workday"] | None


class APIProposal(Model):
    config: Custom | None = None
    unsupported: bool = False


@dataclass
class OnboardingResult:
    status: StrategyStatus
    strategies: list[Strategy]
    reason: str | None = None
    careers_url: str | None = None


def detect(url, page=None):
    parsed = urlsplit(url)
    host = parsed.hostname
    parts = [part for part in parsed.path.split("/") if part]
    try:
        if host.endswith((".myworkdayjobs.com", ".myworkdaysite.com")):
            if parts[:2] == ["wday", "cxs"] and len(parts) >= 4:
                return Workday(host=host, tenant=parts[2], site=parts[3])
            if len(parts) > 2 and parts[0] == "recruiting":
                return Workday(host=host, tenant=parts[1], site=parts[2])
            if host.endswith(".myworkdayjobs.com") and parts:
                if re.fullmatch(r"[a-z]{2}-[A-Z]{2}", parts[0]):
                    parts = parts[1:]
                if parts and parts[0] not in {"job", "details"}:
                    return Workday(host=host, tenant=host.split(".")[0], site=parts[0])
        if host in {"job-boards.greenhouse.io", "boards.greenhouse.io"}:
            if parts and parts[0] == "embed":
                params = dict(parse_qsl(parsed.query))
                return Greenhouse(board=params["for"]) if "for" in params else None
            if parts:
                return Greenhouse(board=parts[0])
        if host == "boards-api.greenhouse.io" and parts[:2] == ["v1", "boards"] and len(parts) >= 3:
            return Greenhouse(board=parts[2])
        if host in {"jobs.lever.co", "jobs.eu.lever.co", "api.lever.co", "api.eu.lever.co"}:
            if parts[:2] == ["v0", "postings"]:
                parts = parts[2:]
            if parts:
                return Lever(board=parts[0], region="eu" if ".eu." in host else "global")
        if host == "jobs.ashbyhq.com" and parts:
            return Ashby(board=parts[0])
        if host == "api.ashbyhq.com" and parts[:2] == ["posting-api", "job-board"] and len(parts) >= 3:
            return Ashby(board=parts[2])
        if host.endswith(".avature.net") or (page and page.avature_assets):
            return Avature(listings_url=page.url if page else url)
    except ValidationError:
        return None
    return None


def domain(url):
    return EXTRACT(url).top_domain_under_public_suffix


def is_job_search(url):
    path = urlsplit(url).path.rstrip("/")
    return bool(re.search(
        r"/(?:jobs|searchjobs|search-jobs|job-search|search-results|job-openings|openings|open-positions|open-roles)$"
        r"|/(?:careers|jobs)/search$", path, re.I,
    ))


def is_recruiting_host(url):
    return bool(re.search(r"(?:^|[.-])(?:careers|jobs|recruiting)(?:[.-]|$)", EXTRACT(url).subdomain))


def career_page_priority(url):
    if is_job_search(url):
        return 0
    path = urlsplit(url).path
    if re.search(r"/(?:job|jobdetail|job-details|requisition)/[^/]+", path, re.I):
        return 2
    if is_recruiting_host(url) or re.search(r"/(?:careers?|jobs|openings)(?:/|$)", path, re.I):
        return 1
    return 2


def career_candidate_rank(page):
    has_source = bool(page.ats_links or page.xml_feeds or page.data_urls or page.avature_assets or page.talentbrew_layout)
    return career_page_priority(page.url), not has_source, bool(urlsplit(page.url).query)


def direct_brand_match(company, url):
    simplify = lambda value: "".join(char for char in value.casefold() if char.isascii() and char.isalnum())
    company_label = simplify(re.sub(r"\b(?:inc|ltd|limited|llc|corp|corporation|plc|pvt|gmbh)\b", "", company.name, flags=re.I))
    result = EXTRACT(url)
    return bool(result.suffix and company_label and simplify(result.domain) == company_label)


class Evidence:
    def __init__(self, company, http, search, audit: Audit | None = None):
        self.company, self.http, self.searcher = company, http, search
        self.audit = audit
        self.search_results: set[str] = set()
        self.search_titles: dict[str, str] = {}
        self.search_cache: dict[str, list[dict]] = {}
        self.primary_search_domain: str | None = None
        self.pages: dict[str, PageLinks] = {}
        self.page_failures: dict[str, Blocked | FetchError] = {}
        self.career_candidates: dict[str, tuple[Board, PageLinks]] = {}
        self.explicit = company.website
        self.checked_strategies: set[str] = set()
        self.checked_feeds: set[tuple[str, str]] = set()
        self.adapter_issue: str | None = None

    async def search(self, args):
        hits, _ = await self._search(args.query)
        return hits

    async def search_with_answer(self, args):
        return await self._search(args.query, include_answer=True)

    async def _search(self, query, *, include_answer=False):
        answer_search = getattr(self.searcher, "search_with_answer", None) if include_answer else None
        if answer_search is None and query in self.search_cache:
            return self.search_cache[query], None
        try:
            if answer_search is None:
                hits, answer = await self.searcher.search(query), None
            else:
                hits, answer = await answer_search(query)
        except FetchError as exc:
            if self.audit:
                self.audit.discovery("web_search", "failed", error=exc)
            raise
        output = []
        for hit in hits:
            try:
                url = public_url(hit["url"])
            except Blocked:
                continue
            self.search_results.add(url)
            self.search_titles[url] = hit.get("title", "")
            output.append({**hit, "url": url})
        self.search_cache[query] = output
        if self.audit:
            self.audit.discovery("web_search", "ok", results=len(output), has_answer=bool(answer))
        return output, answer

    async def page(self, url):
        url = public_url(url)
        if url in self.page_failures:
            raise self.page_failures[url]
        if url not in self.pages:
            try:
                response = await self.http.fetch(url, max_body=PAGE_LIMIT, html_prefix=True)
            except (Blocked, FetchError) as exc:
                self.page_failures[url] = exc
                if self.audit:
                    self.audit.discovery("page_fetch", "failed", url=url, error=exc)
                raise
            page = PageLinks(response.url)
            page.feed(response.body.decode("utf-8", errors="replace"))
            page.close()
            self.pages[url] = self.pages[response.url] = page
            if self.audit:
                self.audit.discovery("page_fetch", "ok", url=page.url, http_status=response.status,
                                     links=len(page.links), ats_links=len(page.ats_links), xml_feeds=len(page.xml_feeds))
        return self.pages[url]

    async def inspect(self, args):
        page = await self.page(args.url)
        links = sorted(dict.fromkeys([*page.ats_links, *page.links]), key=lambda url: (
            not bool(detect(url)), not bool(re.search(r"careers?|jobs?|join|opportunit", url, re.I)),
        ))[:32]
        return {"url": page.url, "title": page.title, "links": links}

    async def platform(self, args):
        page = await self.page(args.url)
        return [
            {"url": url, "config": config.model_dump(mode="json")}
            for url in [page.url, *page.ats_links]
            if (config := detect(url, page if url == page.url else None)) is not None
        ][:12]

    async def verify_board(self, board):
        if (
            not self.explicit and board.careers_url in self.search_results
            and career_page_priority(board.careers_url) < 2 and self.is_searched_brand(board.careers_url)
        ):
            careers = await self.page(board.careers_url)
            if domain(careers.url) == domain(board.careers_url):
                return Board(careers_url=careers.url, official_url=careers.url), careers
        official = await self.page(self.explicit or board.official_url)
        official_domain = domain(official.url)
        if self.explicit:
            authoritative = bool(official_domain and domain(self.explicit) == official_domain)
        else:
            authoritative = self.is_searched_brand(official.url)
        if not authoritative:
            raise FetchError("search evidence could not establish the company's official domain")
        careers = await self.page(board.careers_url)
        reached = {official.url}
        for _ in range(3):
            for url in list(reached):
                page = self.pages.get(url)
                if page:
                    reached.update(page.links)
            reached.update(self.pages[url].url for url in list(reached) if url in self.pages)
        if careers.url not in reached and board.careers_url not in reached:
            # A searched first-party careers page can be separate from the corporate nav.
            if domain(careers.url) != official_domain or not (
                board.careers_url in self.search_results or careers.url in self.search_results
                or self.explicit == board.careers_url
            ):
                raise FetchError("careers board could not be linked to the official company site")
        return Board(careers_url=careers.url, official_url=official.url), careers

    def searched_brand_pages(self):
        return sorted(
            (url for url in self.search_results if self.is_searched_brand(url)),
            key=lambda url: (career_page_priority(url), bool(urlsplit(url).query), len(url), url),
        )

    def site_access_issue(self):
        for url, error in self.page_failures.items():
            if not self.is_searched_brand(url):
                continue
            if isinstance(error, RobotsAccessDenied):
                return str(error)
            if isinstance(error, Blocked) or error.status in {401, 403}:
                return f"site access failed on {urlsplit(url).hostname} ({error})"
        return None

    def is_searched_brand(self, url):
        official_domain = domain(url)
        if not official_domain:
            return False
        if self.primary_search_domain and official_domain != self.primary_search_domain:
            return False
        titles = [title for hit, title in self.search_titles.items() if domain(hit) == official_domain]
        if not titles:
            return False
        if direct_brand_match(self.company, url):
            return True
        name = company_words(self.company.name)
        if len(name) < 2 or EXTRACT(url).domain != "".join(word[0] for word in name):
            return False
        for title in titles:
            words = re.findall(r"[a-z0-9]+", title.casefold())
            if any(words[index:index + len(name)] == name for index in range(len(words))):
                return True
        return False


def route_matches(config, observed):
    if observed.method != config.method or endpoint(observed.url) != endpoint(config.url):
        return False
    ignored = {config.pagination.parameter, config.pagination.limit_parameter} if config.pagination else set()
    actual = parse_qsl(urlsplit(observed.url).query, keep_blank_values=True)
    expected = parse_qsl(urlsplit(config.url).query, keep_blank_values=True)
    if config.method == "POST":
        return (
            observed.body is not None and sorted(actual) == sorted(expected)
            and {key: value for key, value in observed.body.items() if key not in ignored}
            == {key: value for key, value in config.body.items() if key not in ignored}
        )
    actual = [(key, value) for key, value in actual if key not in ignored]
    expected = [(key, value) for key, value in expected if key not in ignored]
    return sorted(actual) == sorted(expected)


def observed_links(sample, base):
    if isinstance(sample, dict):
        return set().union(*(observed_links(value, base) for value in sample.values()))
    if isinstance(sample, list):
        return set().union(*(observed_links(value, base) for value in sample))
    if isinstance(sample, str) and sample.startswith(("https://", "http://", "/")):
        try:
            return {public_url(urljoin(base, sample))}
        except Blocked:
            pass
    return set()


class APIEvidence:
    def __init__(self, board, page, http, browser, audit: Audit):
        self.board = board
        self.http, self.browser = http, browser
        self.audit = audit
        self.pages = {board.careers_url, *page.links}
        self.inspected = set()
        self.observations: dict[tuple[str, str], Observation] = {}

    async def inspect(self, args):
        url = public_url(args.url)
        if url not in self.pages:
            self.audit.discovery("network_inspection", "rejected", reason="page_not_in_board_evidence")
            raise Blocked("page is outside the verified board evidence or inspection budget")
        if url not in self.inspected and len(self.inspected) >= 3:
            self.audit.discovery("network_inspection", "rejected", url=url, reason="page_budget_exceeded")
            raise Blocked("page is outside the verified board evidence or inspection budget")
        if url not in self.inspected:
            observations = await self.browser.inspect(url)
            self.inspected.add(url)
            self.audit.discovery(
                "network_inspection", "ok", url=url, requests=len(observations),
                json_responses=sum(item.sample is not None for item in observations),
                post_requests=sum(item.method == "POST" for item in observations),
            )
            for observed in observations:
                self.observations[(observed.method, observed.url)] = observed
                self.pages.update(observed_links(observed.sample, self.board.careers_url))
        return [asdict(item) for item in self.observations.values() if item.sample is not None or item.method == "POST"][:16]

    async def test(self, args):
        url = public_url(args.url, require_https=True)
        if ("GET", url) not in self.observations:
            raise Blocked("restricted API testing requires an observed GET")
        from .browser import json_sample
        response = await self.http.fetch(url, retries=0, max_body=350_000, redirect_hosts={urlsplit(url).hostname})
        return json_sample(response.json())


async def verify_hosted_job(adapter, job, employer, official_domain):
    record = await adapter.get_job_record(job)
    expected = company_words(employer)
    if isinstance(adapter.config, Greenhouse):
        name = get(record, "company_name")
        description = get(record, "content")
        description = unescape(description) if isinstance(description, str) else None
        organization_url = None
    else:
        name = get(record, "hiringOrganization.name")
        description = get(record, "jobPostingInfo.jobDescription")
        organization_url = get(record, "hiringOrganization.url")
    words = company_words(name) if isinstance(name, str) else []
    if isinstance(adapter.config, Workday):
        words = words[:len(expected)]
    if not expected or words != expected or not plain(description):
        raise FetchError("hosted posting could not be matched to the employer")

    if official_domain:
        for link in [organization_url, *JobPostingMarkup(description).links]:
            try:
                if domain(public_url(link)) == official_domain:
                    return
            except Blocked:
                continue
    raise FetchError("hosted posting did not link to the employer's official domain")


async def verify_strategy(http, strategy, *, approved_post=None, observations=None, official_job_ids=None,
                          hosted_employer=None):
    adapter = adapter_for(http, strategy, approved_post=approved_post)
    result = await adapter.get_all_jobs(verify=True)
    if not result.complete and result.issue != "verification sample":
        raise FetchError(result.issue or "could not verify pagination")
    if isinstance(strategy.config, Custom) and not result.jobs:
        raise FetchError("custom feed has no records to verify")
    if isinstance(strategy.config, JobJSON) and not result.jobs:
        raise FetchError("JSON job feed has no public records to verify")
    if isinstance(strategy.config, JobXML) and not result.jobs:
        raise FetchError("XML job feed has no records to verify")
    if isinstance(strategy.config, JobPostingSitemap) and not result.jobs:
        raise FetchError("job sitemap has no employer-matched postings to verify")
    if isinstance(strategy.config, TalentBrewHTML) and not result.jobs:
        raise FetchError("TalentBrew listing has no public postings to verify")
    if official_job_ids is not None:
        official_domain = domain(strategy.board.official_url)
        if not any(job.ref in official_job_ids and domain(job.url) == official_domain for job in result.jobs):
            raise FetchError("Greenhouse feed could not be matched to the official listings")
    sample = result.jobs[:2]
    if hosted_employer and (not isinstance(strategy.config, (Greenhouse, Workday)) or not sample):
        raise FetchError("no public postings to verify the employer")
    for job in sample:
        config = strategy.config
        if observations is not None and isinstance(config, Custom) and config.detail:
            sample_url = detail_url(config, job.ref)
            if job is result.jobs[0] and ("GET", sample_url) not in observations:
                if not any(method == "GET" and detail_url(config, item.ref) == url
                           for method, url in observations for item in result.jobs[:10]):
                    raise FetchError("custom detail route was not observed on the board")
        if hosted_employer:
            await verify_hosted_job(adapter, job, hosted_employer, domain(strategy.board.official_url))
        else:
            await adapter.get_job_details(job)


class Onboarding:
    def __init__(self, http, harness: Harness, search, browser: Browser):
        self.http, self.harness, self.search, self.browser = http, harness, search, browser
        self.audit = harness.audit

    async def run(self, company: Company):
        with self.audit.onboarding(company.name):
            self.audit.discovery("run", "started")
            evidence = Evidence(company, self.http, self.search, self.audit)
            result = await self._run_with_deadline(company, evidence)
            if result.strategies:
                result.careers_url = result.strategies[0].board.careers_url
            elif evidence.career_candidates:
                page = min((page for _, page in evidence.career_candidates.values()), key=career_candidate_rank)
                if career_page_priority(page.url) < 2:
                    result.careers_url = page.url
            self.audit.discovery("run", result.status.value, strategies=len(result.strategies))
            return result

    async def _run_with_deadline(self, company, evidence):
        if not company.website and self.search is None:
            return OnboardingResult(
                StrategyStatus.UNRESOLVED, [], "add an official website or configure web search",
            )
        try:
            async with asyncio.timeout(210):
                return await self._run(company, evidence)
        except (TimeoutError, AgentError, FetchError, Blocked) as exc:
            self.audit.discovery("discovery", "failed", error=exc,
                                 reason="onboarding_timeout" if isinstance(exc, TimeoutError) else None)
            reason = str(exc) or "onboarding timed out"
            if evidence.adapter_issue and reason not in evidence.adapter_issue:
                reason = f"{evidence.adapter_issue}. {reason}"
            return OnboardingResult(StrategyStatus.UNRESOLVED, [], reason)

    async def _run(self, company, evidence):
        if company.website:
            if detect(company.website) is not None:
                board = Board(careers_url=company.website, official_url=company.website)
                verified = await self._verify_known(board, [company.website], evidence)
            else:
                board, anchor = await evidence.verify_board(
                    Board(careers_url=company.website, official_url=company.website),
                )
                if career_page_priority(anchor.url) < 2:
                    evidence.career_candidates[anchor.url] = (board, anchor)
                verified = await self._verify_known(board, [anchor.url, *anchor.ats_links], evidence)
                if not verified:
                    verified = await self._verify_advertised_xml(board, anchor, evidence)
            if verified:
                return OnboardingResult(StrategyStatus.VERIFIED, verified)

        tools = {
            "inspect_page": Tool(UrlArgs, evidence.inspect, "Fetch a public page and return its links."),
            "detect_ats": Tool(UrlArgs, evidence.platform, "Detect supported ATS boards from public links."),
        }
        if self.search is not None:
            tools["search"] = Tool(SearchArgs, evidence.search, "Search the public web.")
        initial_hits = []
        page_issue = None
        if company.website:
            starting_point = "Start from the supplied official website and follow careers links. "
            if self.search is not None:
                starting_point += "Search the web if the website does not lead to the careers page. "
        else:
            try:
                initial_hits = await evidence.search(SearchArgs(query=f"{company.name} careers"[:240]))
            except FetchError as exc:
                page_issue = str(exc)
            evidence.primary_search_domain = next(
                (domain(hit["url"]) for hit in initial_hits if direct_brand_match(company, hit["url"])),
                None,
            )
            direct_listings = (
                url for url in evidence.searched_brand_pages() if career_page_priority(url) < 2
                and (is_job_search(url) or is_recruiting_host(url))
            )
            for url in islice(direct_listings, 3):
                verified = await self._verify_search_anchor(evidence, url)
                if verified:
                    return OnboardingResult(StrategyStatus.VERIFIED, verified)
            starting_point = "Start with official job search results and dedicated recruiting sites. "
        instructions = (
            "Find one official public job listing board for this company. "
            f"{starting_point}"
            "Fetch pages and inspect links, redirects, and ATS hints. "
            "Return careers_url and its supporting official_url. Prefer a listing page over a single job. "
            "Only use URLs supported by observed evidence."
        )
        input_data = company.model_dump(mode="json")
        if initial_hits:
            input_data["search_results"] = initial_hits
        try:
            board = await self.harness.run("company_onboarding", instructions, input_data, tools, Board)
            board, page = await evidence.verify_board(board)
        except (AgentError, Blocked, FetchError) as exc:
            page_issue = str(exc)
        else:
            verified = await self._verify_known(board, [page.url, *page.ats_links], evidence)
            if verified:
                return OnboardingResult(StrategyStatus.VERIFIED, verified)
            branded = await self._verify_branded_greenhouse(board, page, evidence)
            if branded:
                return OnboardingResult(StrategyStatus.VERIFIED, [branded])
            evidence.career_candidates[page.url] = (board, page)

        if not company.website:
            verified = await self._verify_searched_careers_links(evidence)
            if verified:
                return OnboardingResult(StrategyStatus.VERIFIED, verified)
            if not evidence.career_candidates:
                strategy = await self._verify_independent_workday_board(evidence)
                if strategy:
                    return OnboardingResult(StrategyStatus.VERIFIED, [strategy])

        primary_candidates = {}
        alternate_candidates = []
        for board, page in sorted(evidence.career_candidates.values(), key=lambda candidate: career_candidate_rank(candidate[1])):
            url = urlsplit(page.url)
            route = (url.netloc, url.path.rstrip("/"))
            if route in primary_candidates:
                alternate_candidates.append((board, page))
            else:
                primary_candidates[route] = (board, page)
        candidates = [*primary_candidates.values(), *alternate_candidates][:3]
        if not candidates:
            reason = evidence.site_access_issue() or page_issue
            raise FetchError(reason or "search evidence could not establish an official careers page")
        for board, page in candidates:
            self.audit.discovery("candidate", "selected", url=page.url, priority=career_page_priority(page.url))
            verified = await self._verify_advertised_xml(board, page, evidence)
            if verified:
                return OnboardingResult(StrategyStatus.VERIFIED, verified)
        for board, page in candidates:
            strategy = await self._verify_jobposting_sitemap(company, board, page)
            if strategy:
                return OnboardingResult(StrategyStatus.VERIFIED, [strategy])
        for board, page in candidates:
            strategy = await self._verify_paginated_html(company, board, page, evidence)
            if strategy:
                return OnboardingResult(StrategyStatus.VERIFIED, [strategy])
        for board, page in candidates:
            strategy = await self._verify_script_data(company, board, page)
            if strategy:
                return OnboardingResult(StrategyStatus.VERIFIED, [strategy])
        if self.search is not None:
            strategy = await self._verify_searched_ats(candidates[0][0], evidence)
            if strategy:
                return OnboardingResult(StrategyStatus.VERIFIED, [strategy])
        unverified = []
        for board, page in candidates:
            try:
                result = await self._discover_api(board, page)
            except (AgentError, Blocked, FetchError) as exc:
                self.audit.discovery("feed_discovery", "failed", url=page.url, error=exc,
                                     reason="agent_failed" if isinstance(exc, AgentError) else None)
                result = OnboardingResult(StrategyStatus.UNRESOLVED, [], str(exc))
            if result.status in {StrategyStatus.VERIFIED, StrategyStatus.REVIEW}:
                return result
            unverified.append((page.url, result))
        url, result = min(unverified, key=lambda attempt: (
            career_page_priority(attempt[0]), attempt[1].status == StrategyStatus.UNSUPPORTED,
        ))
        host = urlsplit(url).hostname
        if result.status == StrategyStatus.UNRESOLVED:
            raise FetchError(f"could not verify a feed on {host} ({result.reason})")
        if evidence.adapter_issue:
            raise FetchError(evidence.adapter_issue)
        return OnboardingResult(result.status, [], f"{result.reason} on {host}")

    async def _verify_paginated_html(self, company, board, page, evidence):
        if not page.talentbrew_layout or urlsplit(page.url).query:
            return None
        try:
            config = TalentBrewHTML(listings_url=page.url, employer=company.name)
            strategy = Strategy(board=board, config=config, evidence=list(dict.fromkeys([board.official_url, page.url])))
        except ValidationError:
            return None
        self.audit.discovery("adapter", "started", url=page.url, platform=config.platform.value)
        try:
            await verify_strategy(self.http, strategy)
        except (Blocked, FetchError) as exc:
            self.audit.discovery("adapter", "failed", url=page.url, platform=config.platform.value, error=exc)
            evidence.adapter_issue = f"{config.platform.value}: {exc}"
            return None
        self.audit.discovery("adapter", "verified", url=page.url, platform=config.platform.value)
        return strategy

    async def _verify_advertised_xml(self, board, page, evidence):
        if urlsplit(page.url).query:
            return []
        for url in page.xml_feeds:
            key = (page.url, url)
            if key in evidence.checked_feeds:
                continue
            if len(evidence.checked_feeds) >= 4:
                break
            evidence.checked_feeds.add(key)
            self.audit.discovery("published_xml_feed", "started", url=url)
            try:
                config = JobXML(listings_url=page.url, feed_url=url, employer=evidence.company.name)
                strategy = Strategy(board=board, config=config,
                                    evidence=list(dict.fromkeys([board.official_url, page.url, config.feed_url])))
                await verify_strategy(self.http, strategy)
            except (Blocked, FetchError, ValidationError) as exc:
                self.audit.discovery("published_xml_feed", "failed", url=url, error=exc,
                                     reason="invalid_xml_config" if isinstance(exc, ValidationError) else None)
                continue
            self.audit.discovery("published_xml_feed", "verified", url=url)
            return [strategy]
        return []

    async def _verify_script_data(self, company, board, page):
        if urlsplit(page.url).query or not is_job_search(page.url):
            return None
        seen = set()
        async for asset, url in self._script_data_sources(page):
            if url in seen:
                continue
            if len(seen) >= 4:
                break
            seen.add(url)
            self.audit.discovery("script_job_feed", "started", url=url)
            try:
                response = await self.http.fetch(url, accept="application/json", max_body=1_500_000,
                                                 retries=0, redirect_hosts={urlsplit(page.url).hostname})
                config = job_feed_config(page.url, url, company.name, response.json())
                if config is None:
                    self.audit.discovery("script_job_feed", "skipped", url=url, reason="unrecognized_job_snapshot")
                    continue
                strategy = Strategy(board=board, config=config, evidence=list(dict.fromkeys([
                    board.official_url, page.url, asset, url,
                ])))
                await verify_strategy(self.http, strategy)
            except (Blocked, FetchError, ValidationError) as exc:
                self.audit.discovery("script_job_feed", "failed", url=url, error=exc,
                                     reason="invalid_job_snapshot" if isinstance(exc, ValidationError) else None)
                continue
            self.audit.discovery("script_job_feed", "verified", url=url)
            return strategy
        return None

    async def _script_data_sources(self, page):
        for url in page.data_urls:
            yield page.url, url
        assets = dict.fromkeys(route_scripts(page.url, page.scripts, page.chunks))
        for asset in islice(assets, 4):
            try:
                response = await self.http.fetch(asset, max_body=1_500_000, retries=0,
                                                 redirect_hosts={urlsplit(page.url).hostname})
            except (Blocked, FetchError) as exc:
                self.audit.discovery("careers_script", "failed", url=asset, error=exc)
                continue
            for url in declared_data_urls(page.url, response.body.decode("utf-8", errors="replace")):
                yield asset, url

    async def _verify_jobposting_sitemap(self, company, board, page):
        if (
            not is_job_search(page.url)
            or domain(page.url) != domain(board.official_url)
            or urlsplit(page.url).query
        ):
            self.audit.discovery("sitemap", "skipped", url=page.url, reason="ineligible_listings_page")
            return None
        if not any(jobposting_ref(page.url, link) for link in page.links):
            self.audit.discovery("sitemap", "skipped", url=page.url, reason="unrecognized_job_links")
            return None
        try:
            sitemaps = await self.http.sitemaps(page.url)
        except (FetchError, Blocked) as exc:
            self.audit.discovery("sitemap", "failed", url=page.url, error=exc)
            return None
        candidates = list(islice(sitemaps, 3))
        if not candidates:
            self.audit.discovery("sitemap", "skipped", url=page.url, reason="no_advertised_sitemap")
        for url in candidates:
            try:
                config = JobPostingSitemap(listings_url=page.url, sitemap_url=url, employer=company.name)
                strategy = Strategy(board=board, config=config,
                                    evidence=list(dict.fromkeys([board.official_url, page.url, config.sitemap_url])))
                await verify_strategy(self.http, strategy)
            except (Blocked, FetchError, ValidationError) as exc:
                self.audit.discovery("sitemap", "failed", url=url, error=exc,
                                     reason="invalid_sitemap_config" if isinstance(exc, ValidationError) else None)
                continue
            self.audit.discovery("sitemap", "verified", url=url)
            return strategy
        return None

    async def _discover_api(self, board, page):
        self.audit.discovery("feed_discovery", "started", url=page.url)
        api = APIEvidence(board, page, self.http, self.browser, self.audit)
        await api.inspect(UrlArgs(url=board.careers_url))
        proposal = await self.harness.run(
            "api_discovery",
            "Discover an existing public JSON jobs feed from the verified careers page. Use inspect_network "
            "on that page first and inspect a linked job if its detail mapping is needed. Use only observed "
            "endpoints. Prefer GET. For POST, propose only a known read-only operation for explicit human "
            "review. Return a Custom config using dot-separated JSON paths. Use the empty string for a root "
            "array. Return unsupported=true only if inspection confirms there is no reusable permitted feed.",
            board.model_dump(mode="json"),
            {
                "inspect_network": Tool(UrlArgs, api.inspect, "Load an observed board page in an isolated browser."),
                "test_endpoint": Tool(UrlArgs, api.test, "Read an exact observed public GET endpoint."),
            },
            APIProposal,
        )
        if not proposal.config:
            if api.inspected and proposal.unsupported:
                self.audit.discovery("feed_discovery", "unsupported", url=page.url, reason="agent_proposed_no_feed")
                return OnboardingResult(StrategyStatus.UNSUPPORTED, [], "no permitted reusable feed was found")
            raise FetchError("no custom strategy was verified")
        matching = [
            item for item in api.observations.values()
            if item.url.startswith("https:") and route_matches(proposal.config, item)
        ]
        if not matching:
            raise FetchError("proposed endpoint was not observed on the verified board")
        strategy = Strategy(board=board, config=proposal.config, evidence=list(dict.fromkeys([
            board.official_url, board.careers_url, *[entry.url for entry in matching[:3]],
        ])))
        if proposal.config.method == "POST":
            return OnboardingResult(StrategyStatus.REVIEW, [strategy], "custom read-only POST requires operator review")
        await verify_strategy(self.http, strategy, observations=api.observations)
        return OnboardingResult(StrategyStatus.VERIFIED, [strategy])

    async def _verify_search_anchor(self, evidence, url):
        try:
            anchor = await evidence.page(url)
        except (Blocked, FetchError):
            return []
        if domain(anchor.url) != domain(url):
            return []
        board = Board(careers_url=anchor.url, official_url=anchor.url)
        if career_page_priority(anchor.url) < 2:
            evidence.career_candidates.setdefault(anchor.url, (board, anchor))
        verified = await self._verify_known(board, [anchor.url, *anchor.ats_links], evidence)
        return verified or await self._verify_advertised_xml(board, anchor, evidence)

    async def _verify_searched_careers_links(self, evidence):
        anchors = evidence.searched_brand_pages()
        if not anchors or (not evidence.career_candidates and (
            evidence.site_access_issue() or career_page_priority(anchors[0]) == 2
        )):
            query = f"{evidence.company.name} official careers jobs"[:240]
            try:
                await evidence.search(SearchArgs(query=query))
            except FetchError:
                pass
            anchors = evidence.searched_brand_pages()
        frontier = deque()
        for url in anchors[:4]:
            verified = await self._verify_search_anchor(evidence, url)
            if verified:
                return verified
            anchor = evidence.pages.get(url)
            if anchor is not None and domain(anchor.url) == domain(url):
                frontier.append((anchor, anchor.url, 0))

        visited = {page.url for page, _, _ in frontier}
        visits = 0
        while frontier and visits < 12:
            anchor, official_url, hops = frontier.popleft()
            links = [
                link for link in anchor.links
                if link not in visited and career_page_priority(link) < 2
                and (domain(link) == domain(anchor.url) or is_job_search(link))
            ]
            links.sort(key=lambda link: (career_page_priority(link), bool(urlsplit(link).query), len(link)))
            for link in links[:min(4, 12 - visits)]:
                visited.add(link)
                visits += 1
                try:
                    page = await evidence.page(link)
                except (Blocked, FetchError):
                    continue
                board = Board(careers_url=page.url, official_url=official_url)
                evidence.career_candidates.setdefault(page.url, (board, page))
                verified = await self._verify_known(board, [link, page.url, *page.ats_links], evidence)
                if verified:
                    return verified
                if hops == 0 and career_page_priority(page.url) == 1 and domain(page.url) == domain(official_url):
                    frontier.append((page, official_url, hops + 1))
        return []

    async def _verify_known(self, board, urls, evidence):
        verified = []
        candidates = list(urls)
        for url in urls:
            linked = detect(url, evidence.pages.get(url))
            if isinstance(linked, Avature):
                original = urlsplit(linked.listings_url)
                for hit in evidence.search_titles:
                    alternate = detect(hit, evidence.pages.get(hit))
                    if isinstance(alternate, Avature):
                        parsed = urlsplit(alternate.listings_url)
                        if parsed.hostname == original.hostname and parsed.path.split("/")[-2].casefold() == original.path.split("/")[-2].casefold():
                            candidates.append(alternate.listings_url)
        for url in candidates:
            if len(evidence.checked_strategies) >= 4:
                break
            if (config := detect(url, evidence.pages.get(url))) is None:
                continue
            strategy = Strategy(
                board=board, config=config,
                evidence=list(dict.fromkeys([board.official_url, board.careers_url, url])),
            )
            if strategy.source_key in evidence.checked_strategies:
                continue
            evidence.checked_strategies.add(strategy.source_key)
            platform = config.platform.value
            self.audit.discovery("adapter", "started", url=url, platform=platform)
            try:
                await verify_strategy(self.http, strategy)
            except (FetchError, Blocked) as exc:
                self.audit.discovery("adapter", "failed", url=url, platform=platform, error=exc)
                evidence.adapter_issue = f"{config.platform.value}: {exc}"
            except ValueError:
                self.audit.discovery("adapter", "failed", url=url, platform=platform, reason="invalid_adapter_data")
                evidence.adapter_issue = f"{config.platform.value}: invalid adapter data"
            else:
                self.audit.discovery("adapter", "verified", url=url, platform=platform)
                verified.append(strategy)
        return verified

    async def _verify_searched_ats(self, board, evidence):
        strategy = await self._verify_hosted_search_hits(board, evidence, list(evidence.search_titles))
        if strategy:
            return strategy
        query = f"what ats does {evidence.company.name} use"
        try:
            hits, answer = await evidence.search_with_answer(SearchArgs(query=query))
        except FetchError:
            return None
        strategy = await self._verify_hosted_search_hits(board, evidence, [hit["url"] for hit in hits])
        if strategy or not answer or len(evidence.checked_strategies) >= 4:
            return strategy

        try:
            async with asyncio.timeout(25):
                hint = await self.harness.run(
                    "ats_search_hint",
                    "Use the search answer and result snippets to choose a recruiting platform for a follow-up "
                    "search for this company's public job listings. Look for evidence about the public jobs "
                    "board specifically. Return platform=null when you have no supported lead.",
                    {"company": evidence.company.name, "careers_url": board.careers_url,
                     "search_answer": answer, "search_results": hits},
                    {}, ATSHint,
                )
            platform = hint.platform
        except (AgentError, TimeoutError):
            mentioned = set(re.findall(r"\b(?:greenhouse|workday)\b", answer.casefold()))
            platform = mentioned.pop() if len(mentioned) == 1 else None

        if platform is None:
            return None
        host = {"greenhouse": "greenhouse.io", "workday": "myworkdayjobs.com"}[platform]
        try:
            company = evidence.company.name.replace('"', " ")
            hits = await evidence.search(SearchArgs(query=f'"{company}" careers jobs site:{host}'))
        except FetchError:
            return None
        return await self._verify_hosted_search_hits(board, evidence, [hit["url"] for hit in hits])

    async def _verify_hosted_search_hits(self, board, evidence, urls):
        labels = {"".join(company_words(evidence.company.name)),
                  re.sub(r"[^a-z0-9]", "", EXTRACT(board.official_url).domain.casefold())}
        labels.discard("")
        for url in urls:
            if len(evidence.checked_strategies) >= 4:
                break
            config = detect(url)
            if isinstance(config, Greenhouse):
                tenant = config.board
            elif isinstance(config, Workday):
                tenant = config.tenant
            else:
                continue
            if re.sub(r"[^a-z0-9]", "", tenant.casefold()) not in labels:
                continue
            strategy = Strategy(board=board, config=config, evidence=list(dict.fromkeys([
                board.official_url, board.careers_url, url,
            ])))
            if strategy.source_key in evidence.checked_strategies:
                continue
            evidence.checked_strategies.add(strategy.source_key)
            platform = config.platform.value
            self.audit.discovery("searched_ats", "started", url=url, platform=platform)
            try:
                await verify_strategy(self.http, strategy, hosted_employer=evidence.company.name)
            except (Blocked, FetchError) as exc:
                self.audit.discovery("searched_ats", "failed", url=url, platform=platform, error=exc)
                continue
            self.audit.discovery("searched_ats", "verified", url=url, platform=platform)
            return strategy
        return None

    async def _verify_independent_workday_board(self, evidence):
        official_domain = evidence.primary_search_domain
        if not official_domain or not any(
            domain(url) == official_domain and isinstance(error, RobotsAccessDenied)
            for url, error in evidence.page_failures.items()
        ):
            return None
        official = next(url for url in evidence.search_titles if domain(url) == official_domain)
        company = evidence.company
        search_name = company.name.replace('"', " ")
        try:
            await evidence.search(SearchArgs(query=f'"{search_name}" site:myworkdayjobs.com'))
        except FetchError:
            return None
        label = "".join(company_words(company.name))
        for hit in evidence.search_titles:
            config = detect(hit)
            if not isinstance(config, Workday) or not config.host.endswith(".myworkdayjobs.com"):
                continue
            if re.sub(r"[-_]", "", config.tenant.casefold()) != label:
                continue
            careers = f"https://{config.host}/{config.site}"
            board = Board(careers_url=careers, official_url=official)
            strategy = Strategy(board=board, config=config, evidence=[official, hit])
            if strategy.source_key in evidence.checked_strategies:
                continue
            if len(evidence.checked_strategies) >= 4:
                return None
            evidence.checked_strategies.add(strategy.source_key)
            try:
                await verify_strategy(self.http, strategy, hosted_employer=company.name)
            except (Blocked, FetchError):
                continue
            return strategy
        return None

    async def _verify_branded_greenhouse(self, board, page, evidence):
        official_domain = domain(board.official_url)
        slug = EXTRACT(board.official_url).domain
        if not official_domain or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", slug):
            return None
        def posting_ids(links):
            ids = set()
            for url in links:
                if domain(url) == official_domain:
                    path = urlsplit(url).path
                    match = re.search(r"^/(?:careers|jobs)/.+?/(\d+)(?:/apply)?/?$", path)
                    if match:
                        ids.add(match[1])
            return ids

        job_ids = posting_ids(page.links)
        if not job_ids:
            listing_links = [
                url for url in page.links
                if domain(url) == official_domain
                and re.search(r"/(?:jobs|careers)/(?:search|open-roles)/?$|/jobs/?$", urlsplit(url).path)
            ]
            for url in listing_links[:3]:
                try:
                    candidate = await evidence.page(url)
                except (Blocked, FetchError):
                    continue
                if domain(candidate.url) == official_domain and (job_ids := posting_ids(candidate.links)):
                    page = candidate
                    board = Board(careers_url=page.url, official_url=board.official_url)
                    break
        if not job_ids:
            return None
        endpoint = f"https://boards-api.greenhouse.io/v1/boards/{slug}"
        strategy = Strategy(board=board, config=Greenhouse(board=slug),
                            evidence=list(dict.fromkeys([board.official_url, page.url, endpoint])))
        if strategy.source_key in evidence.checked_strategies:
            return None
        try:
            await verify_strategy(self.http, strategy, official_job_ids=job_ids)
        except (FetchError, Blocked):
            return None
        return strategy
