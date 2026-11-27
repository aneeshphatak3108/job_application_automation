import asyncio
import json
import os
from argparse import Namespace

import httpx
import pytest

from job_automation.adapters import adapter_for
from job_automation.browser import Observation
from job_automation.cli import onboard, read_companies
from job_automation.filters import Filters, filter_description, filter_listing
from job_automation.harness import AgentError, Audit, Harness, Limits, Tool
from job_automation.models import Board, Company, Custom, Job, Strategy, StrategyStatus, Verdict
from job_automation.net import Blocked, FetchError, PublicResponse
from job_automation.onboarding import Onboarding, OnboardingResult, UrlArgs, detect
from job_automation.store import Store
from job_automation.workflow import retrieve

CAREERS = "https://acme.com/careers"
OFFICIAL = "https://acme.com/"
WD = "https://wd1.myworkdaysite.com/recruiting/acme/Acme"
WD_API = "https://wd1.myworkdaysite.com/wday/cxs/acme/Acme"
GH = "https://job-boards.greenhouse.io/acme"
GH_API = "https://boards-api.greenhouse.io/v1/boards/acme/jobs"
CUSTOM_API = "https://api.acme.com/openings"


def config_for(board=WD):
    return Strategy(board=Board(careers_url=board, official_url=OFFICIAL),
                    config=detect(board), evidence=[OFFICIAL, board])


def custom_for(**changes):
    args = {
        "url": CUSTOM_API, "records": "jobs",
        "fields": {"id": "id", "url": "url", "title": "title", "description": "description"},
    }
    args.update(changes)
    return Custom(**args)


def posting(ref, title="Engineer"):
    return {"externalPath": f"/job/{ref}", "title": title, "bulletFields": [ref], "locationsText": "Bengaluru"}


class Http:
    def __init__(self, routes):
        self.routes = routes
        self.requests = []

    async def fetch(self, url, *, method="GET", body=None, post_policy=None, **kwargs):
        record = (method, url, body)
        self.requests.append(record)
        if method == "POST":
            assert post_policy(url, body)
        if url not in self.routes:
            raise FetchError("fixture endpoint unavailable")
        value = self.routes[url]
        if callable(value):
            value = value(body)
        if isinstance(value, Exception):
            raise value
        encoded = value.encode() if isinstance(value, str) else json.dumps(value).encode()
        return PublicResponse(url, 200, {}, encoded)


class Model:
    def __init__(self, actions):
        self.actions = iter(actions)
        self.calls = 0

    async def decide(self, messages, max_tokens):
        self.calls += 1
        return json.dumps(next(self.actions)), 100


class Search:
    async def search(self, query):
        return [{"url": CAREERS, "title": "Acme Careers", "description": "Official job board"}]


class Browser:
    def __init__(self, observations):
        self.observations = observations
        self.calls = []

    async def inspect(self, url):
        self.calls.append(url)
        return self.observations


def tool(name, **arguments):
    return {"tool": name, "arguments": arguments}


def board_proposal():
    return {"final": {"official_url": OFFICIAL, "careers_url": CAREERS}}


def job_feed(*ids):
    return {"jobs": [
        {"id": ref, "url": f"/job/{ref}", "title": "Engineer", "description": "<p>Public job description.</p>"}
        for ref in ids
    ]}


@pytest.mark.parametrize("url, expected", [
    ("https://acme.wd5.myworkdayjobs.com/en-US/Acme", "workday"),
    (WD, "workday"),
    (GH, "greenhouse"),
    ("https://boards.greenhouse.io/embed/job_board?for=acme", "greenhouse"),
    ("https://jobs.eu.lever.co/acme", "lever"),
    ("https://jobs.ashbyhq.com/acme", "ashby"),
])
def test_detect(url, expected):
    assert detect(url).platform == expected


def test_known_board_pagination_and_description(tmp_path):
    http = Http({
        OFFICIAL: f'<a href="{CAREERS}">Jobs</a>',
        CAREERS: f'<iframe src="{WD}"></iframe>',
        f"{WD_API}/jobs": lambda body: {
            "total": 2, "jobPostings": [posting(f'R{body["offset"]}')],
        },
        f"{WD_API}/job/R0": {"jobPostingInfo": {"jobDescription": "<p>Build software.</p><script>hidden</script>"}},
        f"{WD_API}/job/R1": {"jobPostingInfo": {"jobDescription": "<p>Build software.</p>"}},
    })
    model = Model([tool("search", query="Acme careers"), board_proposal()])
    browser = Browser([])
    result = asyncio.run(Onboarding(http, Harness(model, Audit(tmp_path / "audit")), Search(), browser).run(Company(name="Acme")))
    assert result.status == StrategyStatus.VERIFIED
    assert result.strategies[0].config.platform == "workday"
    assert [body["offset"] for method, _, body in http.requests if method == "POST"] == [0, 1]
    assert not browser.calls
    adapter = adapter_for(http, result.strategies[0])
    listing = asyncio.run(adapter.get_all_jobs())
    assert listing.complete
    assert listing.jobs[0].url == WD + "/job/R0"
    assert asyncio.run(adapter.get_job_details(listing.jobs[0])) == "Build software."
    assert model.calls == 2


@pytest.mark.parametrize("use_search", [False, True])
@pytest.mark.parametrize("use_gemini", [False, True])
def test_cli_onboards_with_official_website_or_tavily(tmp_path, monkeypatch, use_search, use_gemini):
    csv = tmp_path / "companies.csv"
    csv.write_text(f"company,website\nAcme,{'' if use_search else OFFICIAL}\n")
    monkeypatch.delenv("BRAVE_SEARCH_API_KEY", raising=False)
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    if use_search:
        monkeypatch.setenv("TAVILY_API_KEY", "fixture-search-key")
    if use_gemini:
        monkeypatch.setenv("GEMINI_API_KEY", "fixture-gemini-key")
        monkeypatch.setenv("JOB_AUTOMATION_MODEL", "gemini-3.5-flash-lite")
    else:
        monkeypatch.setenv("JOB_AUTOMATION_MODEL", "fixture-model")
    if not use_gemini or use_search:
        monkeypatch.setenv("OPENAI_API_KEY", "fixture-model-key")
    monkeypatch.setenv("JOB_AUTOMATION_AUDIT", str(tmp_path / "audit"))
    http = Http({
        OFFICIAL: f'<a href="{CAREERS}">Jobs</a>',
        CAREERS: f'<a href="{GH}">Job listings</a>',
        GH_API: {"jobs": [], "meta": {"total": 0}},
    })
    actions = iter([
        tool("search", query="Acme careers") if use_search else tool("inspect_page", url=OFFICIAL),
        board_proposal(),
    ])
    searches = []
    model_requests = []

    def provider(request):
        payload = json.loads(request.content)
        if request.url.host == "api.tavily.com":
            assert request.method == "POST" and request.url.path == "/search"
            assert request.headers["Authorization"] == "Bearer fixture-search-key"
            assert payload["search_depth"] == "basic"
            assert payload["auto_parameters"] is False
            searches.append(payload["query"])
            return httpx.Response(200, json={
                "results": [{"url": CAREERS, "title": "Acme Careers", "content": "Official board"}],
            })
        model_requests.append(request.url.host)
        if use_gemini:
            assert request.url.host == "generativelanguage.googleapis.com"
            assert request.url.path == "/v1beta/models/gemini-3.5-flash-lite:generateContent"
            assert request.headers["x-goog-api-key"] == "fixture-gemini-key"
            assert "authorization" not in request.headers
            assert payload["generationConfig"] == {"responseMimeType": "application/json", "maxOutputTokens": 1800}
            assert len(payload["systemInstruction"]["parts"]) == 1
            roles = ["user"] if len(model_requests) == 1 else ["user", "model", "user"]
            assert [item["role"] for item in payload["contents"]] == roles
            return httpx.Response(200, json={
                "candidates": [{"content": {"parts": [
                    {"thought": True, "text": "fixture reasoning"},
                    {"text": json.dumps(next(actions))},
                ]}}],
                "usageMetadata": {"totalTokenCount": 100},
            })
        assert request.url.host == "api.openai.com"
        assert request.headers["Authorization"] == "Bearer fixture-model-key"
        return httpx.Response(200, json={
            "choices": [{"message": {"content": json.dumps(next(actions))}}], "usage": {"total_tokens": 100},
        })

    class StoreFixture:
        def upsert_company(self, company):
            return {"id": 1, "website": company.website, "onboarding_status": "UNRESOLVED"}

        def save_onboarding(self, company_id, result):
            assert company_id == 1
            assert result.status == StrategyStatus.VERIFIED
            assert result.strategies[0].config.platform == "greenhouse"

    async_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: async_client(
        transport=httpx.MockTransport(provider), **kwargs,
    ))
    rows = asyncio.run(onboard(Namespace(csv=csv, refresh=False, workers=1), StoreFixture(), http))
    assert rows[0]["status"] == "VERIFIED"
    assert searches == (["Acme careers"] if use_search else [])
    assert len(model_requests) == 2


def test_known_board_failure_routes_to_verified_custom_feed(tmp_path):
    http = Http({OFFICIAL: f'<a href="{CAREERS}">Jobs</a>',
                 CAREERS: f'<iframe src="{GH}"></iframe>', CUSTOM_API: job_feed("1", "2")})
    config = custom_for().model_dump(mode="json")
    browser = Browser([Observation(CUSTOM_API, "GET", job_feed("1", "2"))])
    model = Model([
        tool("search", query="Acme careers"), board_proposal(),
        tool("inspect_network", url=CAREERS), tool("test_endpoint", url=CUSTOM_API),
        {"final": {"config": config}},
    ])
    result = asyncio.run(Onboarding(http, Harness(model, Audit(tmp_path / "audit")), Search(), browser).run(Company(name="Acme")))
    assert result.status == StrategyStatus.VERIFIED
    assert result.strategies[0].config == custom_for()
    assert browser.calls == [CAREERS]


@pytest.mark.parametrize("method, expected", [("GET", StrategyStatus.UNRESOLVED), ("POST", StrategyStatus.REVIEW)])
def test_custom_evidence_and_post_review(tmp_path, method, expected):
    http = Http({OFFICIAL: f'<a href="{CAREERS}">Jobs</a>', CAREERS: "<title>Acme Careers</title>"})
    config = custom_for(method=method, body={} if method == "POST" else None)
    browser = Browser([Observation(CUSTOM_API, "POST", body={})])
    model = Model([
        tool("search", query="Acme careers"), board_proposal(), tool("inspect_network", url=CAREERS),
        {"final": {"config": config.model_dump(mode="json")}},
    ])
    result = asyncio.run(Onboarding(http, Harness(model, Audit(tmp_path / "audit")), Search(), browser).run(Company(name="Acme")))
    assert result.status == expected
    assert all(url != CUSTOM_API for _, url, _ in http.requests)
    if result.strategies:
        with pytest.raises(Blocked):
            adapter_for(http, result.strategies[0])
        with pytest.raises(Blocked):
            adapter_for(http, result.strategies[0], approved_post="other")
        assert adapter_for(http, result.strategies[0], approved_post=result.strategies[0].digest)


def test_company_association_is_required(tmp_path):
    target = "https://unrelated.com/jobs"
    http = Http({OFFICIAL: "<title>Acme</title>", target: "<title>Acme Jobs</title>"})
    model = Model([
        tool("search", query="Acme careers"),
        {"final": {"official_url": OFFICIAL, "careers_url": target}},
    ])
    result = asyncio.run(Onboarding(http, Harness(model, Audit(tmp_path / "audit")), Search(), Browser([])).run(Company(name="Acme")))
    assert (result.status, result.strategies) == (StrategyStatus.UNRESOLVED, [])
    assert "could not be linked" in result.reason


def test_bad_harness_actions_are_blocked_and_audit_omits_inputs(tmp_path):
    replies = []

    async def handler(args):
        replies.append(args.url)
        return args.url

    path = tmp_path / "audit"
    model = Model([
        tool("shell", url="SECRET"),
        tool("approved", url="https://acme.com", unexpected="SECRET"),
        tool("approved", url="https://acme.com"),
        board_proposal(),
    ])
    harness = Harness(model, Audit(path))
    result = asyncio.run(harness.run("fixture", "instructions", {}, {"approved": Tool(UrlArgs, handler, "Read")}, Board))
    assert result.careers_url == CAREERS
    assert replies == ["https://acme.com"]
    audit = path.read_text()
    assert "rejected" in audit and "validated" in audit
    assert not any(value in audit for value in ("SECRET", "acme.com", "shell"))


def test_onboarding_audit_correlates_feed_discovery_without_raw_tool_data(tmp_path):
    audit = Audit(tmp_path / "audit.jsonl")
    browser = Browser([Observation(CUSTOM_API, "GET", {"jobs": ["PRIVATE_RESPONSE"]})])
    http = Http({OFFICIAL: f'<a href="{CAREERS}">Careers</a>', CAREERS: "<title>Acme Careers</title>"})
    model = Model([
        board_proposal(),
        tool("inspect_network", url="https://other.com/PRIVATE_PATH?page=PRIVATE_QUERY"),
        {"final": {"unsupported": True}},
    ])
    result = asyncio.run(Onboarding(http, Harness(model, audit), Search(), browser).run(Company(name="Acme")))
    content = audit.path.read_text()
    events = [json.loads(line) for line in content.splitlines()]

    assert result.status == StrategyStatus.UNSUPPORTED
    assert {event["company"] for event in events} == {"Acme"}
    assert len({event["onboarding_id"] for event in events}) == 1
    assert any(event["action"] == "candidate" and event["host"] == "acme.com" and event["route_id"]
               for event in events)
    assert any(event["action"] == "network_inspection" and event.get("json_responses") == 1 for event in events)
    assert any(event.get("reason") == "page_not_in_board_evidence" for event in events)
    assert any(event.get("reason") == "agent_proposed_no_feed" for event in events)
    assert events[-1]["status"] == "UNSUPPORTED"
    assert "PRIVATE_" not in content
    assert "other.com" not in content


def test_harness_budget_stops_before_model_call(tmp_path):
    model = Model([board_proposal()])
    harness = Harness(model, Audit(tmp_path / "audit"), Limits(tokens=10))
    with pytest.raises(AgentError, match="token budget"):
        asyncio.run(harness.run("fixture", "instructions", {}, {}, Board))
    assert model.calls == 0


def test_repeated_and_capped_workday_pages_are_incomplete():
    def list_page(body):
        return {"total": 3, "jobPostings": [posting("R1")] if body["offset"] == 0 else []}

    for page in (list_page, {"total": 3, "jobPostings": [posting("R1")]}):
        http = Http({f"{WD_API}/jobs": page})
        result = asyncio.run(adapter_for(http, config_for()).get_all_jobs())
        assert not result.complete
        assert len(result.jobs) == 1
        assert result.issue


def test_cursor_pagination_and_normalization():
    strategy = Strategy(board=Board(careers_url=CAREERS, official_url=OFFICIAL), evidence=[CAREERS],
                        config=custom_for(pagination={
                            "mode": "cursor", "parameter": "cursor", "next_cursor": "next", "total": "total",
                        }))
    http = Http({
        CUSTOM_API: {**job_feed("J1"), "next": "page2", "total": 2},
        CUSTOM_API + "?cursor=page2": {**job_feed("J2"), "next": None, "total": 2},
    })
    result = asyncio.run(adapter_for(http, strategy).get_all_jobs())
    assert result.complete
    assert [(job.ref, job.url) for job in result.jobs] == [
        ("J1", "https://acme.com/job/J1"), ("J2", "https://acme.com/job/J2"),
    ]


def test_greenhouse_lever_and_ashby_normalization():
    greenhouse = {"jobs": [{"id": 3, "title": "Engineer", "absolute_url": f"{GH}/jobs/3",
                            "location": {"name": "Bengaluru"}, "requisition_id": "R1"}], "meta": {"total": 1}}
    lever_url = "https://jobs.eu.lever.co/acme"
    lever_api = "https://api.eu.lever.co/v0/postings/acme"
    ashby_url = "https://jobs.ashbyhq.com/acme"
    ashby_api = "https://api.ashbyhq.com/posting-api/job-board/acme"
    http = Http({
        GH_API: greenhouse, f"{GH_API}/3": {"content": "&lt;p&gt;Greenhouse&lt;/p&gt;"},
        lever_api + "?mode=json&limit=100&skip=0": [
            {"id": "3", "text": "Engineer", "hostedUrl": f"{lever_url}/3", "applyUrl": f"{lever_url}/3/apply",
             "categories": {"location": "Bengaluru"}},
        ],
        lever_api + "?mode=json&limit=100&skip=1": [],
        lever_api + "/3?mode=json": {"descriptionPlain": "Lever", "lists": [{"content": "<li>Requirement</li>"}]},
        ashby_api: {"jobs": [
            {"title": "Engineer", "jobUrl": f"{ashby_url}/3", "location": "Bengaluru", "descriptionPlain": "Ashby"},
            {"title": "Unlisted role", "jobUrl": f"{ashby_url}/4", "isListed": False},
        ]},
    })
    for url, description in ((GH, "Greenhouse"), (lever_url, "Lever\nRequirement"), (ashby_url, "Ashby")):
        adapter = adapter_for(http, config_for(url))
        listing = asyncio.run(adapter.get_all_jobs())
        assert listing.complete and len(listing.jobs) == 1
        assert listing.jobs[0].location == "Bengaluru"
        assert asyncio.run(adapter.get_job_details(listing.jobs[0])) == description


@pytest.mark.parametrize("description, verdict", [
    ("Minimum qualifications:\n5+ years of experience", Verdict.FAIL),
    ("Minimum 1–3 years of software engineering experience", Verdict.PASS),
    ("Preferred qualifications:\n5+ years of experience", Verdict.UNKNOWN),
    ("Minimum 5 years of experience or equivalent education", Verdict.UNKNOWN),
])
def test_hard_filter_preserves_ambiguity(description, verdict):
    filters = Filters(locations=["Bengaluru"], exclude_titles=["Director"], max_required_years=2)
    job = Job(ref="1", title="Engineer", url=CAREERS, location="Bengaluru")
    listing, reasons = filter_listing(job, filters, False)
    assert filter_description(description, listing, reasons, filters)[0] == verdict
    assert filter_listing(job, filters, True)[0] == Verdict.FAIL


def test_remote_without_geography_keeps_location_ambiguous():
    job = Job(ref="1", title="Engineer", url=CAREERS, location="Remote")
    assert filter_listing(job, Filters(locations=["Bengaluru"]), False)[0] == Verdict.UNKNOWN
    assert filter_listing(job, Filters(locations=["Remote"]), False)[0] == Verdict.PASS


def test_csv_import_deduplicates_and_retains_official_website(tmp_path):
    path = tmp_path / "companies.csv"
    path.write_text("company,website\nAcme,\nACME,https://acme.com\nOther,\n")
    assert read_companies(path) == [Company(name="ACME", website=OFFICIAL), Company(name="Other")]


@pytest.mark.skipif(not os.environ.get("JOB_AUTOMATION_TEST_DATABASE"), reason="requires a disposable PostgreSQL database")
def test_postgres_repeated_retrieval_partial_closure_and_review():
    http = Http({
        f"{WD_API}/jobs": {"total": 2, "jobPostings": [posting("R1"), posting("R2", "Director")]},
        f"{WD_API}/job/R1": {"jobPostingInfo": {"jobDescription": "<p>Minimum 1 year of experience.</p>"}},
        GH_API: {"jobs": [{"id": 1, "title": "Engineer", "absolute_url": f"{GH}/jobs/1",
                            "location": {"name": "Bengaluru"}, "requisition_id": "R1"}]},
    })
    filters = Filters(locations=["Bengaluru"], exclude_titles=["Director"], max_required_years=2)
    with Store(os.environ["JOB_AUTOMATION_TEST_DATABASE"]) as store, store.command():
        company = Company(name="Acme")
        company_id = store.upsert_company(company)["id"]
        store.save_onboarding(company_id, OnboardingResult(StrategyStatus.VERIFIED, [config_for(), config_for(GH)]))
        pending = Strategy(board=Board(careers_url=CAREERS, official_url=OFFICIAL), evidence=[CAREERS],
                           config=custom_for(method="POST", body={}))
        store.save_onboarding(company_id, OnboardingResult(StrategyStatus.REVIEW, [pending]))
        assert store.reviews()[0]["digest"] == pending.digest_for(company_id)
        initial = asyncio.run(retrieve(store, http, filters))
        assert [job["requisition_id"] for job in initial["jobs"]] == ["R1"]
        assert all("Director" not in url and "R2" not in url for _, url, _ in http.requests)
        assert len([url for _, url, _ in http.requests if url.endswith(("/R1", "/jobs/1"))]) == 1
        first = store.connection.execute(
            "SELECT first_seen, changed_at FROM job_observations WHERE job_ref = '/job/R1'",
        ).fetchone()
        http.routes[f"{WD_API}/jobs"] = {"total": 2, "jobPostings": [posting("R1")]}
        partial = asyncio.run(retrieve(store, http, filters))
        assert partial["sources"][0]["status"] == "partial"
        before = store.connection.execute("SELECT * FROM job_observations WHERE job_ref = '/job/R2'").fetchone()
        assert before["closed_at"] is None
        assert store.connection.execute(
            "SELECT first_seen, changed_at FROM job_observations WHERE job_ref = '/job/R1'",
        ).fetchone() == first
        http.routes[f"{WD_API}/jobs"] = {"total": 1, "jobPostings": [posting("R1")]}
        store.record_application(company, "r1", None)
        assert asyncio.run(retrieve(store, http, filters))["jobs"] == []
        after = store.connection.execute("SELECT * FROM job_observations WHERE job_ref = '/job/R2'").fetchone()
        assert after["closed_at"] is not None
        assert after["last_seen"] == before["last_seen"]
        store.approve(pending.digest_for(company_id), company_id, pending)
        assert not store.reviews()
        assert store.sources()[-1].approved_post == pending.digest


def test_explicit_known_board_verifies_without_model(tmp_path):
    http = Http({GH_API: {"jobs": [], "meta": {"total": 0}}})
    model = Model([])
    browser = Browser([])
    result = asyncio.run(Onboarding(
        http, Harness(model, Audit(tmp_path / "audit")), None, browser,
    ).run(Company(name="Acme", website=GH)))
    assert result.status == StrategyStatus.VERIFIED
    assert model.calls == 0
    assert not browser.calls


def test_workday_keeps_paging_when_later_pages_omit_the_total():
    def page(body):
        offset = body["offset"]
        return {"total": 3 if offset == 0 else 0,
                "jobPostings": [posting(f"R{offset}")] if offset < 3 else []}

    http = Http({f"{WD_API}/jobs": page})
    adapter = adapter_for(http, config_for())
    listing = asyncio.run(adapter.get_all_jobs())
    assert listing.complete
    assert [job.requisition_id for job in listing.jobs] == ["R0", "R1", "R2"]
    assert [body["offset"] for _, _, body in http.requests] == [0, 1, 2, 3]


def test_onboarding_uses_supplied_site_as_identity_anchor(tmp_path):
    http = Http({
        CAREERS: "<title>Acme Careers</title>",
        CUSTOM_API: job_feed("1", "2"),
    })
    browser = Browser([Observation(CUSTOM_API, "GET", job_feed("1", "2"))])
    model = Model([
        {"final": {"official_url": "https://acme-parent.com/", "careers_url": CAREERS}},
        tool("inspect_network", url=CAREERS),
        {"final": {"config": custom_for().model_dump(mode="json")}},
    ])
    onboarding = Onboarding(http, Harness(model, Audit(tmp_path / "audit")), None, browser)
    result = asyncio.run(onboarding.run(Company(name="Acme", website=CAREERS)))
    assert result.status == StrategyStatus.VERIFIED
    assert result.strategies[0].board.official_url == CAREERS


def test_name_only_discovers_branded_greenhouse_from_matching_job_id(tmp_path):
    http = Http({
        OFFICIAL: f'<a href="{CAREERS}">Jobs</a>',
        CAREERS: '<a href="/careers/listing/engineer/123">Engineer</a>',
        GH_API: {"jobs": [{"id": 123, "title": "Engineer",
                           "absolute_url": "https://acme.com/jobs/listing/engineer/123"}],
                 "meta": {"total": 1}},
        GH_API + "/123": {"content": "<p>Build software.</p>"},
    })
    model = Model([tool("search", query="Acme careers"), board_proposal()])
    browser = Browser([])
    onboarding = Onboarding(http, Harness(model, Audit(tmp_path / "audit")), Search(), browser)
    result = asyncio.run(onboarding.run(Company(name="Acme")))
    assert result.status == StrategyStatus.VERIFIED
    assert result.strategies[0].config == detect(GH)
    assert browser.calls == []


@pytest.mark.parametrize(("employer", "employer_link", "status"), [
    ("Acme, Inc.", OFFICIAL, StrategyStatus.VERIFIED),
    ("Other Employer", OFFICIAL, StrategyStatus.UNSUPPORTED),
    ("Acme", "https://unrelated.org/", StrategyStatus.UNSUPPORTED),
])
def test_ats_focused_search_verifies_hosted_board_with_employer_evidence(tmp_path, employer, employer_link, status):
    hosted_job = GH + "/jobs/123"
    lookalike = "https://job-boards.greenhouse.io/acme-partners/jobs/456"
    queries = []

    class FocusedSearch:
        async def search(self, query):
            queries.append(query)
            if query == "what ats does Acme use":
                return [{"url": lookalike, "title": "Acme careers"},
                        {"url": hosted_job, "title": "Engineer at Acme"}]
            return [{"url": CAREERS, "title": "Acme Careers"}]

    http = Http({
        CAREERS: "<title>Acme Careers</title>",
        GH_API: {"jobs": [{"id": 123, "title": "Engineer", "absolute_url": hosted_job}], "meta": {"total": 1}},
        GH_API + "/123": {"company_name": employer,
                         "content": f'&lt;p&gt;Build software at &lt;a href="{employer_link}"&gt;our company&lt;/a&gt;.&lt;/p&gt;'},
    })
    browser = Browser([])
    model = Model([board_proposal(), {"final": {"unsupported": True}}])
    result = asyncio.run(Onboarding(
        http, Harness(model, Audit(tmp_path / "audit")), FocusedSearch(), browser,
    ).run(Company(name="Acme")))

    assert result.status == status
    assert result.careers_url == CAREERS
    assert queries == ["Acme careers", "what ats does Acme use"]
    assert not any("acme-partners" in url for _, url, _ in http.requests)
    if status == StrategyStatus.VERIFIED:
        assert result.strategies[0].config == detect(hosted_job)
        assert hosted_job in result.strategies[0].evidence
        assert browser.calls == []
    else:
        assert result.strategies == []
        assert browser.calls == [CAREERS]


@pytest.mark.parametrize("model_available", [True, False])
def test_tavily_answer_guides_search_for_a_verified_ats(tmp_path, model_available):
    from job_automation.providers import TavilySearch

    hosted_job = GH + "/jobs/123"
    article = "https://example.com/recruiting"
    answer = "Acme uses Greenhouse for its public job postings."
    queries = []

    def provider(request):
        payload = json.loads(request.content)
        query = payload["query"]
        queries.append((query, payload["include_answer"]))
        if query == "what ats does Acme use":
            return httpx.Response(200, json={"answer": answer, "results": [{"url": article, "title": "Hiring"}]})
        url = hosted_job if "site:greenhouse.io" in query else CAREERS
        return httpx.Response(200, json={"results": [{"url": url, "title": "Acme Jobs"}]})

    class AnswerModel(Model):
        async def decide(self, messages, max_tokens):
            if self.calls == 1:
                evidence = json.loads(messages[-1]["content"])
                assert evidence["search_answer"] == answer
                assert evidence["search_results"][0]["url"] == article
                if not model_available:
                    raise AgentError("model temporarily unavailable")
            return await super().decide(messages, max_tokens)

    http = Http({
        CAREERS: "<title>Acme Careers</title>",
        GH_API: {"jobs": [{"id": 123, "title": "Engineer", "absolute_url": hosted_job}], "meta": {"total": 1}},
        GH_API + "/123": {"company_name": "Acme", "content": f'<a href="{OFFICIAL}">About Acme</a>'},
    })
    browser = Browser([])
    audit = Audit(tmp_path / "audit")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
            model = AnswerModel([board_proposal(), {"final": {"platform": "greenhouse"}}])
            onboarding = Onboarding(http, Harness(model, audit), TavilySearch(client, "fixture-key"), browser)
            return await onboarding.run(Company(name="Acme"))

    result = asyncio.run(run())
    assert result.status == StrategyStatus.VERIFIED
    assert result.strategies[0].config == detect(hosted_job)
    assert hosted_job in result.strategies[0].evidence
    assert browser.calls == []
    assert queries == [
        ("Acme careers", False), ("what ats does Acme use", True), ('"Acme" careers jobs site:greenhouse.io', False),
    ]
    assert answer not in audit.path.read_text()


def test_name_only_recovers_workday_redirect_from_first_party_search_hit(tmp_path):
    jobs_link = "https://acme.com/en/jobs/"
    unrelated = "https://careers.vendor.com/acme"

    class RedirectHttp(Http):
        async def fetch(self, url, **kwargs):
            if url == jobs_link:
                return PublicResponse(WD, 200, {}, b"<title>Workday</title>")
            return await super().fetch(url, **kwargs)

    http = RedirectHttp({
        unrelated: "<title>Third-party board</title>",
        CAREERS: f'<a href="{jobs_link}">Find open roles</a>',
        f"{WD_API}/jobs": {"total": 1, "jobPostings": [posting("R1")]},
        f"{WD_API}/job/R1": {"jobPostingInfo": {"jobDescription": "<p>Build software.</p>"}},
    })
    model = Model([
        tool("search", query="Acme careers"),
        {"final": {"official_url": unrelated, "careers_url": unrelated}},
    ])
    browser = Browser([])
    onboarding = Onboarding(http, Harness(model, Audit(tmp_path / "audit")), Search(), browser)
    result = asyncio.run(onboarding.run(Company(name="Acme")))
    assert result.status == StrategyStatus.VERIFIED
    assert result.strategies[0].board.official_url == CAREERS
    assert result.strategies[0].board.careers_url == WD
    assert browser.calls == []


@pytest.mark.parametrize("title, accepted", [
    ("Careers at Northshore Instruments", True),
    ("Northshore Insurance vacancies", False),
])
def test_search_proves_company_domains_using_initials(title, accepted):
    from job_automation.onboarding import Evidence, SearchArgs

    class InitialsSearch:
        async def search(self, query):
            return [{"url": "https://careers.ni.com/jobs", "title": title}]

    evidence = Evidence(Company(name="Northshore Instruments, Inc."), None, InitialsSearch())
    asyncio.run(evidence.search(SearchArgs(query="Northshore Instruments careers")))
    assert evidence.is_searched_brand("https://careers.ni.com/jobs") == accepted


def test_checks_searched_careers_page_before_browser_fallback(tmp_path):
    ashby = "https://jobs.ashbyhq.com/acme/123"
    http = Http({
        OFFICIAL: "<title>Acme</title>",
        CAREERS: f'<a href="{ashby}">Engineer</a>',
        "https://api.ashbyhq.com/posting-api/job-board/acme": {
            "jobs": [{"title": "Engineer", "jobUrl": ashby, "descriptionPlain": "Build software."}],
        },
    })
    model = Model([
        tool("search", query="Acme careers"),
        {"final": {"official_url": OFFICIAL, "careers_url": OFFICIAL}},
    ])
    browser = Browser([])
    result = asyncio.run(Onboarding(
        http, Harness(model, Audit(tmp_path / "audit")), Search(), browser,
    ).run(Company(name="Acme")))
    assert result.status == StrategyStatus.VERIFIED
    assert result.strategies[0].config == detect(ashby)
    assert browser.calls == []


def test_discovers_known_board_published_in_inline_page_data():
    from job_automation.onboarding import PageLinks

    page = PageLinks(CAREERS)
    page.feed(
        '<script type="application/json">{"jobs":'
        '["https://jobs.lever.co/acme/123", "https://jobs.lever.co.example.com/fake"]}</script>'
    )
    assert list(page.ats_links) == ["https://jobs.lever.co/acme/123"]


def test_name_only_tries_another_verified_careers_page_after_403(tmp_path):
    blocked_board = CAREERS + "/blocked"
    http = Http({
        OFFICIAL: f'<a href="{CAREERS}">Public careers</a>',
        blocked_board: FetchError("HTTP 403", 403),
        CAREERS: "<title>Acme Careers</title>",
        CUSTOM_API: job_feed("1", "2"),
    })
    browser = Browser([Observation(CUSTOM_API, "GET", job_feed("1", "2"))])
    model = Model([
        tool("search", query="Acme careers"),
        {"final": {"official_url": OFFICIAL, "careers_url": blocked_board}},
        {"final": {"config": custom_for().model_dump(mode="json")}},
    ])
    outcome = asyncio.run(Onboarding(
        http, Harness(model, Audit(tmp_path / "audit")), Search(), browser,
    ).run(Company(name="Acme")))
    assert outcome.status == StrategyStatus.VERIFIED
    assert browser.calls == [CAREERS]
    assert [url for _, url, _ in http.requests].count(blocked_board) == 1


@pytest.mark.parametrize("unsupported", [False, True])
def test_name_only_uses_searched_listings_on_a_separate_careers_host(tmp_path, unsupported):
    from job_automation.net import RobotsAccessDenied

    homepage = "https://www.acme.com/"
    listings = "https://careers.acme.com/us/en/search-results"

    class CareersSearch:
        async def search(self, query):
            return [{"url": homepage, "title": "Acme"}, {"url": listings, "title": "Acme Job Search"}]

    feed = job_feed("1", "2")
    http = Http({
        homepage: RobotsAccessDenied("www.acme.com", 403),
        listings: "<title>Acme Job Search</title>",
        CUSTOM_API: feed,
    })
    browser = Browser([] if unsupported else [Observation(CUSTOM_API, "GET", feed)])
    proposal = {"unsupported": True} if unsupported else {"config": custom_for().model_dump(mode="json")}
    model = Model([
        {"final": {"official_url": homepage, "careers_url": homepage}},
        {"final": proposal},
    ])
    outcome = asyncio.run(Onboarding(
        http, Harness(model, Audit(tmp_path / "audit")), CareersSearch(), browser,
    ).run(Company(name="Acme")))

    assert http.requests[0][1] == listings
    assert browser.calls == [listings]
    if unsupported:
        assert outcome.status == StrategyStatus.UNSUPPORTED
        assert "careers.acme.com" in outcome.reason
        assert outcome.careers_url == listings
    else:
        assert outcome.status == StrategyStatus.VERIFIED
        assert outcome.strategies[0].board.official_url == listings


def test_name_only_searches_for_alternate_careers_host_after_homepage_denial(tmp_path):
    from job_automation.net import RobotsAccessDenied

    homepage = "https://www.acme.com/"
    listings = "https://jobs.acme.com/search-results"

    class CareersSearch:
        async def search(self, query):
            if query == "Acme careers":
                return [{"url": homepage, "title": "Acme"}]
            return [{"url": listings, "title": "Acme Job Search"}]

    http = Http({
        homepage: RobotsAccessDenied("www.acme.com", 403),
        listings: f'<a href="{GH}">Open jobs</a>',
        GH_API: {"jobs": [], "meta": {"total": 0}},
    })
    model = Model([{"final": {"official_url": homepage, "careers_url": homepage}}])
    outcome = asyncio.run(Onboarding(
        http, Harness(model, Audit(tmp_path / "audit")), CareersSearch(), Browser([]),
    ).run(Company(name="Acme")))

    assert outcome.status == StrategyStatus.VERIFIED
    assert outcome.strategies[0].board.official_url == listings
    assert [url for _, url, _ in http.requests] == [homepage, listings, GH_API]


def test_name_only_continues_after_a_candidate_exhausts_its_discovery_retries(tmp_path):
    other = "https://acme.com/jobs"
    http = Http({
        OFFICIAL: f'<a href="{CAREERS}">Careers</a><a href="{other}">Open jobs</a>',
        CAREERS: f'<a href="{other}">Open jobs</a>',
        other: "<title>Acme Job Search</title>",
        CUSTOM_API: job_feed("1", "2"),
    })
    browser = Browser([Observation(CUSTOM_API, "GET", job_feed("1", "2"))])
    model = Model([
        tool("search", query="Acme careers"),
        board_proposal(),
        *[tool("unknown") for _ in range(3)],
        {"final": {"config": custom_for().model_dump(mode="json")}},
    ])
    outcome = asyncio.run(Onboarding(
        http, Harness(model, Audit(tmp_path / "audit")), Search(), browser,
    ).run(Company(name="Acme")))
    assert outcome.status == StrategyStatus.VERIFIED
    assert browser.calls == [other, CAREERS]


def test_name_only_keeps_higher_ranked_employer_when_domains_share_name(tmp_path):
    affiliate = "https://acme.org/careers"

    class AmbiguousSearch:
        async def search(self, query):
            return [
                {"url": CAREERS, "title": "Acme Careers"},
                {"url": affiliate, "title": "Acme Foundation Careers"},
            ]

    http = Http({
        CAREERS: f'<a href="{GH}">Search jobs</a>',
        affiliate: '<a href="https://job-boards.greenhouse.io/acmefoundation">Open roles</a>',
        GH_API: {"jobs": [], "meta": {"total": 0}},
    })
    model = Model([{"final": {"official_url": affiliate, "careers_url": affiliate}}])
    result = asyncio.run(Onboarding(
        http, Harness(model, Audit(tmp_path / "audit")), AmbiguousSearch(), Browser([]),
    ).run(Company(name="Acme")))
    assert result.status == StrategyStatus.VERIFIED
    assert result.strategies[0].board.official_url == CAREERS
    assert result.strategies[0].config == detect(GH)


def test_name_only_discovers_feed_from_externally_hosted_search_link(tmp_path):
    hosted_search = "https://recruiting.example.net/en/careers/SearchJobs"
    http = Http({
        OFFICIAL: f'<a href="{CAREERS}">Careers</a>',
        CAREERS: f'<a href="{hosted_search}">Find open roles</a>',
        hosted_search: "<title>Acme Careers</title>",
        CUSTOM_API: job_feed("1", "2"),
    })
    browser = Browser([Observation(CUSTOM_API, "GET", job_feed("1", "2"))])
    model = Model([
        tool("search", query="Acme careers"),
        board_proposal(),
        {"final": {"config": custom_for().model_dump(mode="json")}},
    ])
    outcome = asyncio.run(Onboarding(
        http, Harness(model, Audit(tmp_path / "audit")), Search(), browser,
    ).run(Company(name="Acme")))
    assert outcome.status == StrategyStatus.VERIFIED
    assert outcome.strategies[0].board.careers_url == hosted_search
    assert browser.calls == [hosted_search]


@pytest.mark.parametrize("has_next, complete", [(True, True), (False, False)])
def test_avature_follows_published_pagination_and_extracts_details(has_next, complete):
    board = "https://acme.avature.net/careers/SearchJobs"
    next_page = board + "/?jobRecordsPerPage=1&jobOffset=1"
    first = "/careers/JobDetail/Engineer/1"
    second = "/careers/JobDetail/Analyst/2"

    def page(href, title):
        return (
            '<div class="list-controls__text__legend" aria-label="2 results"></div>'
            '<article class="article article--result">'
            f'<h3><a href="{href}"><span>{title}</span></a></h3>'
            f'<span class="list-item-location">Bengaluru</span><a href="{href}">Apply</a></article>'
        )

    pagination = '<a href="/careers/SearchJobs/?jobRecordsPerPage=1&amp;jobOffset=1">Next</a>'
    docs = (
        '<div class="field--rich-text"><p>Build software.</p>'
        '<script>hidden</script><p>Maintain it.</p></div>'
    )
    http = Http({
        board: page(first, "Engineer") + (pagination if has_next else ""),
        next_page: page(second, "Analyst"),
        "https://acme.avature.net" + first: docs,
    })
    config = Strategy(board=Board(careers_url=board, official_url=OFFICIAL),
                      config=detect(board), evidence=[OFFICIAL, board])
    adapter = adapter_for(http, config)
    listing = asyncio.run(adapter.get_all_jobs())
    assert listing.complete is complete
    assert [job.title for job in listing.jobs] == (["Engineer", "Analyst"] if complete else ["Engineer"])
    assert listing.jobs[0].location == "Bengaluru"
    assert asyncio.run(adapter.get_job_details(listing.jobs[0])) == "Build software.\n\nMaintain it."


def test_name_only_follows_portal_home_to_branded_avature_listings(tmp_path):
    portal = "https://jobs.acme.com/en_US/externaljobs"
    listings = portal + "/SearchJobs"
    second_page = listings + "/?folderRecordsPerPage=2&folderOffset=2"
    marker = '<link rel="stylesheet" href="https://templates-static-assets.avacdn.net/styles.css">'

    def page(*ids):
        cards = [
            f'<article class="article--result"><a href="{portal}/JobDetail/{ref}">Role {ref}</a></article>'
            for ref in ids
        ]
        return marker + '<div class="list-controls__text__legend" aria-label="2+ results"></div>' + "".join(cards)

    details = ('<article class="article--details"><div class="tf_replaceFieldVideoTokens">'
               '<div class="article__content__view__field__value"><p>Build software.</p></div></div></article>')
    http = Http({
        CAREERS: f'<a href="{portal}">Open roles</a>',
        portal: f'<a href="{listings}">Search jobs</a>',
        listings: page(1, 2) + f'<a href="{second_page.replace("&", "&amp;")}">Next</a>',
        second_page: page(3),
        **{f"{portal}/JobDetail/{ref}": details for ref in (1, 2, 3)},
    })
    assert detect(listings) is None
    browser = Browser([])
    model = Model([{"final": {"official_url": CAREERS, "careers_url": CAREERS}}])
    result = asyncio.run(Onboarding(
        http, Harness(model, Audit(tmp_path / "audit")), Search(), browser,
    ).run(Company(name="Acme")))

    assert result.status == StrategyStatus.VERIFIED
    assert result.careers_url == listings
    assert result.strategies[0].config.platform == "avature"
    assert browser.calls == []
    adapter = adapter_for(http, result.strategies[0])
    found = asyncio.run(adapter.get_all_jobs())
    assert found.complete and [job.ref for job in found.jobs] == ["1", "2", "3"]
    assert asyncio.run(adapter.get_job_details(found.jobs[0])) == "Build software."

    http.routes[second_page] = page(3, 4)
    truncated = asyncio.run(adapter.get_all_jobs())
    assert not truncated.complete and len(truncated.jobs) == 4
    assert "next page link is missing" in truncated.issue

    http.routes[listings] = page(1, 2).replace(marker, "")
    changed_template = asyncio.run(adapter.get_all_jobs())
    assert not changed_template.complete and not changed_template.jobs
    assert "no longer identifies its template" in changed_template.issue


@pytest.mark.parametrize(
    "employer, link, status",
    [
        ("Acme India Private Limited", OFFICIAL, StrategyStatus.VERIFIED),
        ("Unrelated Company", OFFICIAL, StrategyStatus.UNRESOLVED),
        ("Acme India Private Limited", "https://other.com/", StrategyStatus.UNRESOLVED),
    ],
)
def test_workday_board_found_in_search_requires_independent_employer_evidence(tmp_path, employer, link, status):
    from job_automation.net import RobotsAccessDenied

    host = "acme.wd5.myworkdayjobs.com"
    careers = f"https://{host}/Acme_Careers"
    api = f"https://{host}/wday/cxs/acme/Acme_Careers"
    job_url = careers + "/job/R1"
    unrelated_hit = "https://other.wd5.myworkdayjobs.com/Other/job/uses-acme"

    class HostedBoardSearch:
        async def search(self, query):
            if "site:myworkdayjobs.com" in query:
                return [{"url": unrelated_hit, "title": "Other company uses Acme"},
                        {"url": job_url, "title": "Engineer"}]
            return [{"url": CAREERS, "title": "Acme Careers"}]

    http = Http({
        CAREERS: RobotsAccessDenied("acme.com", 403),
        api + "/jobs": {"total": 1, "jobPostings": [posting("R1")]},
        api + "/job/R1": {
            "hiringOrganization": {"name": employer},
            "jobPostingInfo": {"jobDescription": f'<p>Build software at <a href="{link}">our organization</a>.</p>'},
        },
    })
    model = Model([{"final": {"official_url": CAREERS, "careers_url": CAREERS}}])
    browser = Browser([])
    outcome = asyncio.run(Onboarding(
        http, Harness(model, Audit(tmp_path / "audit")), HostedBoardSearch(), browser,
    ).run(Company(name="Acme")))
    assert outcome.status == status
    if status == StrategyStatus.VERIFIED:
        assert outcome.strategies[0].board.careers_url == careers
        assert outcome.strategies[0].evidence == [CAREERS, job_url]
    else:
        assert "HTTP 403" in outcome.reason
    assert browser.calls == []
    assert [url for _, url, _ in http.requests] == [CAREERS, api + "/jobs", api + "/job/R1"]


def test_name_only_finds_public_talentbrew_pages_and_verifies_pagination(tmp_path):
    listing = "https://jobs.acme.com/en/search-jobs"
    first = "https://jobs.acme.com/en/job/pune/engineer/12/1001"
    second = "https://jobs.acme.com/en/job/mumbai/analyst/12/1002"
    next_page = listing + "?p=2"

    def page(number, title, job, next_link=""):
        return (
            '<section id="search-results" data-ajax-url="/en/search-jobs/results" '
            f'data-current-page="{number}" data-total-pages="2" data-total-job-results="2" data-records-per-page="1">'
            f'<a href="{job}" data-title="{title}" data-job-id="100{number}"><span class="job-location">Pune</span></a>'
            f'{next_link}</section>'
        )

    def detail(title):
        posting = {"@type": "JobPosting", "hiringOrganization": {"name": "Acme, Inc."},
                   "title": title, "description": "<p>Build software.</p>"}
        return f'<script type="application/ld+json">{json.dumps(posting)}</script>'

    class JobsSearch:
        async def search(self, query):
            return [{"url": listing, "title": "Acme Jobs"}]

    http = Http({listing: page(1, "Engineer", first, '<a class="next" href="/search-jobs&amp;p=2">Next</a>'),
                 next_page: page(2, "Analyst", second), first: detail("Engineer"), second: detail("Analyst")})
    model = Model([{"final": {"official_url": listing, "careers_url": listing}}])
    browser = Browser([])
    result = asyncio.run(Onboarding(
        http, Harness(model, Audit(tmp_path / "audit")), JobsSearch(), browser,
    ).run(Company(name="Acme")))

    assert result.status == StrategyStatus.VERIFIED
    assert result.careers_url == listing
    assert result.strategies[0].config.platform == "talentbrew_html"
    assert browser.calls == []
    adapter = adapter_for(http, result.strategies[0])
    retrieved = asyncio.run(adapter.get_all_jobs())
    assert retrieved.complete
    assert [(job.ref, job.location) for job in retrieved.jobs] == [("1001", "Pune"), ("1002", "Pune")]
    assert asyncio.run(adapter.get_job_details(retrieved.jobs[0])) == "Build software."

    http.routes[next_page] = http.routes[listing]
    repeated = asyncio.run(adapter.get_all_jobs())
    assert not repeated.complete and [job.ref for job in repeated.jobs] == ["1001"]
    assert "pagination data is inconsistent" in repeated.issue


@pytest.mark.parametrize(
    "second_employer, include_second_in_sitemap, expected_complete",
    [
        ("Acme", True, True),
        ("Other Company", True, False),
        ("Acme", False, False),
    ],
)
def test_jobposting_sitemap_checks_coverage_and_employer(second_employer, include_second_in_sitemap, expected_complete):
    from job_automation.models import JobPostingSitemap

    listing = "https://acme.com/jobs/"
    sitemap = "https://acme.com/sitemap.xml"
    one = listing + "1001/software-engineer/"
    two = listing + "1002/business-analyst/"
    xml = '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
    xml += f"<url><loc>{one}</loc></url>"
    if include_second_in_sitemap:
        xml += f"<url><loc>{two}</loc></url>"
    xml += "</urlset>"

    def posting_html(url, employer, title):
        posting = {
            "@type": "JobPosting", "url": url, "title": title,
            "description": "<p>Build software.</p>",
            "hiringOrganization": {"name": employer},
            "jobLocation": {"address": {"addressLocality": "Bengaluru", "addressCountry": "India"}},
        }
        return '<script type="application/ld&#x2b;json">' + json.dumps(posting) + "</script>"

    http = Http({
        listing: f'<a href="{one}">Engineer</a><a href="{two}">Analyst</a>',
        sitemap: xml,
        one: posting_html(one, "Acme, Inc.", "Software Engineer"),
        two: posting_html(two, second_employer, "Business Analyst"),
    })
    strategy = Strategy(
        board=Board(careers_url=listing, official_url=OFFICIAL),
        config=JobPostingSitemap(listings_url=listing, sitemap_url=sitemap, employer="Acme"),
        evidence=[OFFICIAL, listing, sitemap],
    )
    adapter = adapter_for(http, strategy)
    result = asyncio.run(adapter.get_all_jobs())
    assert result.complete is expected_complete
    if not include_second_in_sitemap:
        assert not result.jobs
        assert "does not cover" in result.issue
    else:
        assert result.jobs[0].title == "Software Engineer"
        assert result.jobs[0].location == "Bengaluru, India"
        assert asyncio.run(adapter.get_job_details(result.jobs[0])) == "Build software."
        if not expected_complete:
            assert "could not be verified" in result.issue


@pytest.mark.parametrize("ref", ["10", "5258ccbc-b3c0-4da6-8a35-92a24646ec05"])
def test_name_only_discovers_jobposting_sitemap_before_browser(tmp_path, ref):
    listing = "https://acme.com/jobs/"
    sitemap = "https://acme.com/sitemap.xml"
    job = listing + ref + "/engineer/"

    class SitemapHttp(Http):
        async def sitemaps(self, url):
            assert url == listing
            return [sitemap]

    posting = {
        "@type": "JobPosting", "url": job, "title": "Engineer", "description": "<p>Build software.</p>",
        "hiringOrganization": {"name": "Acme"},
    }
    http = SitemapHttp({
        CAREERS: f'<a href="{listing}">Search jobs</a>',
        listing: f'<a href="{job}">Engineer</a>',
        sitemap: f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>{job}</loc></url></urlset>',
        job: '<script type="application/ld+json">' + json.dumps(posting) + "</script>",
    })
    model = Model([{"final": {"official_url": CAREERS, "careers_url": CAREERS}}])
    browser = Browser([])
    outcome = asyncio.run(Onboarding(
        http, Harness(model, Audit(tmp_path / "audit")), Search(), browser,
    ).run(Company(name="Acme")))
    assert outcome.status == StrategyStatus.VERIFIED
    assert outcome.strategies[0].config.platform == "jobposting_sitemap"
    assert browser.calls == []


def test_name_only_discovers_advertised_xml_and_checks_completeness_on_retrieval(tmp_path):
    listing = "https://careers.acme.com/en/jobs/"
    feed = listing + "xml/?source=feed"
    first = listing + "5258ccbc-b3c0-4da6-8a35-92a24646ec05/engineer/"
    second = listing + "393527a8-10bd-4817-9be1-15978302110b/analyst/"
    third = listing + "6249af46-20db-40a9-9adc-199394616cb0/designer/"
    html = (
        '<link rel="alternate" type="application/rss+xml" href="https://other.com/jobs.xml">'
        f'<link rel="alternate" type="application/rss+xml" href="{feed}">'
        '<p>Displaying <b>1</b> to <b>2</b> of <b>3</b> matching jobs</p>'
        f'<a href="{first}">Engineer</a><a href="{second}">Analyst</a><a href="?page=2">2</a>'
    )

    def record(url, title, company="Acme, Inc."):
        return (f"<job><url>{url}?source=feed</url><company>{company}</company><title>{title}</title>"
                "<requisitionid>R123</requisitionid><city>Pune</city><country>India</country>"
                "<description><![CDATA[<p>Build software.</p>]]></description></job>")

    visible = record(first, "Engineer") + record(second, "Analyst")
    http = Http({listing: html, feed: f"<source>{visible}{record(third, 'Designer')}</source>"})

    class ListingSearch:
        async def search(self, query):
            return [{"url": listing, "title": "Acme Jobs"}]

    model, browser = Model([]), Browser([])
    outcome = asyncio.run(Onboarding(
        http, Harness(model, Audit(tmp_path / "audit")), ListingSearch(), browser,
    ).run(Company(name="Acme")))
    assert outcome.status == StrategyStatus.VERIFIED
    strategy = outcome.strategies[0]
    assert strategy.config.platform == "job_xml"
    assert browser.calls == [] and model.calls == 0
    assert {url for _, url, _ in http.requests} == {listing, feed}

    adapter = adapter_for(http, strategy)
    complete = asyncio.run(adapter.get_all_jobs())
    assert complete.complete and len(complete.jobs) == 3
    assert complete.jobs[0].requisition_id == "R123"
    assert complete.jobs[0].location == "Pune, India"
    assert asyncio.run(adapter.get_job_details(complete.jobs[0])) == "Build software."

    for xml, issue in [
        (f"<source>{visible}</source>", "does not match the published job total"),
        (f"<source>{visible}{record(third, 'Designer', 'Other Employer')}</source>", "different employer"),
        (f"<source>{visible}{record(first, 'Engineer')}</source>", "duplicate jobs"),
    ]:
        http.routes[feed] = xml
        partial = asyncio.run(adapter.get_all_jobs())
        assert not partial.complete
        assert len(partial.jobs) == 2
        assert issue in partial.issue

    http.routes[feed] = '<!DOCTYPE source [<!ENTITY entry "job">]><source>&entry;</source>'
    unsafe = asyncio.run(adapter.get_all_jobs())
    assert not unsafe.complete and not unsafe.jobs
    assert "unsupported declarations" in unsafe.issue

    http.routes[listing] = '<a href="/en/jobs/">Jobs</a>'
    before = len(http.requests)
    withdrawn = asyncio.run(adapter.get_all_jobs())
    assert not withdrawn.complete and not withdrawn.jobs
    assert "no longer advertise" in withdrawn.issue
    assert [url for _, url, _ in http.requests[before:]] == [listing]


@pytest.mark.parametrize("manifest", [False, True])
def test_name_only_verifies_json_declared_in_careers_scripts(tmp_path, manifest):
    listing = "https://acme.com/careers/job-openings/"
    asset = "https://acme.com/assets/releases/careers-8b07.js"
    feed = "https://acme.com/public/jobs/latest.json"
    first = "https://jobs.vendor.com/acme/1"
    second = "https://jobs.vendor.com/acme/2"
    third = "https://jobs.vendor.com/acme/private"
    script = f'fetch("{feed}"); fetch("https://outside.com/jobs.json"); fetch("/jobs/write", {{method:"POST"}});'
    if manifest:
        html = ('<script>window.___chunkMapping={"component---src-pages-careers-job-openings-index-js":'
                '["/careers-8b07.js"]};</script><script src="/assets/releases/app-1be0.js"></script>')
        snapshot = {"results": [
            {"status": "INTERNAL", "title": "Private role", "applyUrl": third},
            {"status": "PUBLIC", "title": "Engineer", "location": "Pune", "applyUrl": first},
            {"status": "PUBLIC", "title": "Analyst", "location": "Mumbai", "applyUrl": second},
        ], "totalCount": 3}
    else:
        html = f'<script>{script}</script>'
        snapshot = {"data": {"jobs": [
            {"name": "Engineer", "postingUrl": first, "city": "Pune"},
            {"name": "Analyst", "postingUrl": second, "city": "Mumbai"},
        ], "total": 2}}

    def detail(title, employer="Acme, Inc."):
        if not manifest:
            posting = {"@type": "JobPosting", "title": title, "description": "<p>Build software.</p>",
                       "hiringOrganization": {"name": employer}}
            return f'<script type="application/ld+json">{json.dumps(posting)}</script>'
        return (
            '<main itemscope itemtype="https://schema.org/JobPosting">'
            f'<h1 itemprop="title">{title}</h1>'
            '<div itemprop="hiringOrganization" itemscope itemtype="https://schema.org/Organization">'
            f'<meta itemprop="name" content="{employer}"></div>'
            '<div itemprop="description"><p>Build software.</p><script>hidden</script></div></main>'
        )

    http = Http({listing: html, feed: snapshot, asset: script, first: detail("Engineer"), second: detail("Analyst")})
    model = Model([{"final": {"official_url": listing, "careers_url": listing}}])
    browser = Browser([])

    class SearchListing:
        async def search(self, query):
            return [{"url": listing, "title": "Acme Jobs"}]

    outcome = asyncio.run(Onboarding(
        http, Harness(model, Audit(tmp_path / "audit")), SearchListing(), browser,
    ).run(Company(name="Acme")))
    assert outcome.status == StrategyStatus.VERIFIED
    assert outcome.strategies[0].config.platform == "job_json"
    assert (asset in outcome.strategies[0].evidence) is manifest
    assert not browser.calls
    assert {url for _, url, _ in http.requests} <= {listing, feed, asset, first, second}

    adapter = adapter_for(http, outcome.strategies[0])
    result = asyncio.run(adapter.get_all_jobs())
    assert result.complete and [job.title for job in result.jobs] == ["Engineer", "Analyst"]
    assert result.jobs[0].location == "Pune"
    assert asyncio.run(adapter.get_job_details(result.jobs[0])) == "Build software."
    http.routes[first] = detail("Engineer", employer="Other Employer")
    with pytest.raises(FetchError, match="employer and listing title"):
        asyncio.run(adapter.get_job_details(result.jobs[0]))

    total_node = snapshot if manifest else snapshot["data"]
    total_node["totalCount" if manifest else "total"] += 1
    partial = asyncio.run(adapter.get_all_jobs())
    assert not partial.complete and len(partial.jobs) == 2
    assert "does not match its published total" in partial.issue
