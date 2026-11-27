# Job Openings — Subsystem Specification

## Objective
Input: CSV of company names (~500). Output: verified company retrieval configurations and normalized, filtered job openings. Onboard once; retrieve on demand without LLM calls in the normal retrieval path.

## 1. Agent 1 — Company Onboarding
- Find the official job listings URL using web search and page/link/redirect inspection.
- Identify Workday, Greenhouse, Lever, Ashby, other supported ATS, or `unknown`. Prefer deterministic detection when possible; branded domains can hide an ATS.
- An ATS-focused search can supply hosted-board candidates when the official careers page hides the provider. Tavily's generated answer can guide a follow-up search for a supported platform. Validate the tenant, employer name, and employer link from public postings before saving a strategy reached this way.
- Return company, listings URL, platform, adapter parameters (if known) and source evidence. Do not invent endpoints.
- Keep the verified careers link available when retrieval verification remains unresolved.

## 2. Deterministic orchestrator
Agent 1 does not spawn Agent 2. Backend control flow selects the path:

```python
result = await onboarding_agent.run(company)
if result.platform in adapters:
    strategy = build_adapter_config(result)
else:
    strategy = await api_discovery_agent.run(result.careers_url)

if strategy and await validate(strategy, company):
    await save_verified_strategy(company, strategy)
else:
    await mark_unresolved(company)
```

Pseudocode only. Failed known-adapter validation may trigger bounded investigation. Persist multiple sources per company if required.

## 3. Known platform — Python adapters
Implement reusable `get_all_jobs(config)` and `get_job_details(config, job_ref)` methods for each supported ATS. Normalize responses into a common schema.

Workday example (listing and detail requests tested by the user for Wells Fargo):
- Config: host `wd1.myworkdaysite.com`, tenant `wf`, site `WellsFargoJobs`.
- Listing: `POST https://{host}/wday/cxs/{tenant}/{site}/jobs`
- Body: `{"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": ""}`
- Paginate `jobPostings` by offset; check completeness against `total` and detect caps/repeated pages.
- Detail: `GET https://{host}/wday/cxs/{tenant}/{site}{externalPath}`; parse `jobPostingInfo.jobDescription` HTML to text.

Workday CXS is an internal endpoint, not a guaranteed public API. Verify each board and permitted access. Other ATS platforms use their respective API contracts.

The Avature adapter supports public HTML on vendor hosts and first-party recruiting portals that identify the Avature template. It follows published pagination links and checks the listing count. A capped count is a lower bound, so completeness also requires evidence that pagination ended. Job details are fetched over HTTP through the shared access policy.

The TalentBrew HTML adapter follows public numbered pagination, checks the reported job count on every page, and verifies employer and title through structured job details.

The XML adapter reads `<source><job>` feeds advertised by the verified listings page on the same host. It checks employer names, published job links, unique IDs, and the listing's published job total before treating a retrieval as complete.

A verified careers page can declare its job snapshot in a same-host script or route manifest. Onboarding follows bounded public GET references, checks the snapshot's record count and public status values, and validates linked job pages against the employer and title in Schema.org markup. Retrieval reads the stored snapshot and its linked job pages over HTTP.

For careers sites that publish Schema.org `JobPosting` records, an adapter can use a same-host sitemap advertised in robots.txt. The sitemap must cover the numeric or UUID job links on the verified listings page. Every retrieved detail must match the job URL and employer. A failed detail makes the retrieval incomplete.

## 4. Unknown platform — Agent 2 (API Discovery)
Use Playwright to inspect public careers-page network traffic. Identify listing/detail endpoints, request parameters, response field mappings and pagination. Propose a declarative JSON configuration, not executable code. Test with a generic Python API engine; verify records, company identity and pagination. Persist only validated configurations. If no permitted reusable API is found, mark `UNSUPPORTED` or `UNRESOLVED` as appropriate. No recurring browser scraping in MVP.

## 5. Manual retrieval
On user trigger, load verified configurations and fetch listings concurrently with bounded asyncio/HTTPX requests, timeouts, rate limits and retries. No scheduler or task queue initially.
- Normalize and deduplicate by source/company/requisition ID or canonical URL. Track first/last seen and content changes.
- Filter location, clearly unsuitable roles and already-applied jobs before fetching full JDs. Evaluate experience and other hard constraints after detail retrieval; retain ambiguous cases for review (`PASS/FAIL/UNKNOWN`).
- Output company, title, location, requisition ID, posting metadata, official job/application URL and JD to matching stage. Do not mark jobs closed after incomplete or failed fetches.

## 6. Mandatory harness/security
Both agents use the shared harness defined in `Skills.md`.
- Agent 1: search, public page fetch, link inspection, ATS detection. Agent 2: public page fetch, isolated network inspection and restricted API testing.
- Neither may access candidate files, credentials, email, shell or direct database writes.
- Validate all tool arguments and final configurations; revalidate stored configurations at runtime. Block private/internal destinations, unsafe redirects and DNS rebinding; restrict egress, methods, payloads, response sizes and execution budgets. Permit POST only for verified/reviewed read-only operations (e.g. Workday listings).
- Browser worker uses an isolated environment with no personal cookies, files or secrets. External pages and API responses are untrusted data. Never execute generated code or bypass access controls.

## Acceptance criteria
Test known and unknown routing, pagination, normalization, duplicate handling, incomplete fetches and malicious tool/config inputs. Confirm repeated retrieval works without LLM calls and unauthorized actions are blocked. Track failures for later diagnosis or re-onboarding.
