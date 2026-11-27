# Job Application Automation

The local Python CLI onboards companies from a CSV and retrieves normalized job openings on demand. PostgreSQL stores verified job sources, retrieval status, job observations, and jobs you have already applied to.

## Setup

Use Python 3.11 or newer and a local PostgreSQL database. The CLI creates its tables on the first command. Give its database role permission to create tables in the selected database.

```bash
uv sync
export DATABASE_URL='postgresql://localhost/job_automation'
uv run job-automation status
```

Onboarding uses a Gemini or OpenAI model with JSON output. For Gemini, set `GEMINI_API_KEY` and `JOB_AUTOMATION_MODEL=gemini-3.5-flash-lite`. For OpenAI, set `OPENAI_API_KEY` and an OpenAI model ID in `JOB_AUTOMATION_MODEL`. The CLI selects Gemini if both keys are set. To load these settings from `secrets.env`, use `uv run --env-file secrets.env job-automation onboard companies.csv`. [Gemini model documentation](https://aistudio.google.com/docs/models/gemini-3.5-flash-lite)

Onboarding and agent audit events go to `audit.jsonl` by default. Set `JOB_AUTOMATION_AUDIT` to choose another path. Filter by `company` and `onboarding_id` to trace a run from search and candidate selection through browser requests, policy decisions, and its final status. Events identify pages by public hostname and a path fingerprint. URL queries, credentials, prompts, and response bodies are omitted.

For company-name-only lookup, set `TAVILY_API_KEY`. Tavily's free plan includes 1,000 credits per month with no credit card required, and the CLI uses basic searches at one credit per request. The CLI also accepts `BRAVE_SEARCH_API_KEY` and selects Tavily if both keys are set. [Tavily free plan](https://www.tavily.com/pricing) · [Credit usage](https://help.tavily.com/articles/8298987937-billing-credits-usage-limits)

API discovery for custom boards requires Linux with bubblewrap and a Chromium executable. Install the Playwright browser with `uv run playwright install chromium`, or set `JOB_AUTOMATION_CHROMIUM` to the path of an existing Chrome or Chromium binary. If neither is configured, the app checks for Chrome at `/opt/google/chrome/chrome`. Run the CLI as a regular user with access to Linux namespaces. The browser runs in a network namespace, and the trusted process brokers its public reads.

## Onboard companies

Save a CSV with a `company` column and an optional `website` column. Filling in official websites lets you onboard without a search API key. Supply the official website when a company's name and domain differ or when several companies share a name.

```csv
company,website
Example Company,https://example.com/
Another Company,
```

```bash
uv run job-automation onboard companies.csv
uv run job-automation status
```

Onboarding reports `careers_url` when it establishes the official portal, including runs that still need a usable retrieval source.

Onboarding checks supported recruiting platforms, advertised XML feeds, published sitemaps, and public JSON snapshots declared by careers-page scripts before attempting discovery in Chromium. The generic JSON adapter supports inline job descriptions or a verified GET detail endpoint and handles offset, page, and cursor pagination. Custom listing POST requests require review before the CLI sends them. Use `post-reviews` to see the exact proposal, then run `approve-post <digest>` after verifying that the operation only reads a public jobs feed. Previously verified companies and pending reviews are skipped by default. Use `onboard --refresh companies.csv` to recheck them.

## Retrieve openings

```bash
uv run job-automation retrieve --filters filters.json > openings.json
uv run job-automation retrieve --company "Example Company"
uv run job-automation record-applied "Example Company" --requisition REQ-123
```

The filter file is optional. Set any of the following. Location and title terms match whole words or phrases.

```json
{
  "locations": ["Bengaluru", "Hyderabad"],
  "include_titles": ["software engineer", "backend engineer"],
  "exclude_titles": ["director", "principal"],
  "max_required_years": 2
}
```

Retrieval uses verified source configurations and runs without model or search credentials. Its JSON output contains source outcomes and deduplicated jobs with `PASS` or `UNKNOWN` verdicts. Jobs that fail a hard filter are retained in the database. A partial listing updates the jobs it returned. A complete listing can close earlier observations from that source. `status` shows the latest retrieval result for each source.

## Tests

Run `uv run pytest` for the fixture suite. Set `JOB_AUTOMATION_TEST_DATABASE` to a fresh disposable PostgreSQL database to include persistence and repeated-retrieval tests. Set `JOB_AUTOMATION_TEST_BROWSER` to a Chrome or Chromium binary to include the isolated browser fixture.
