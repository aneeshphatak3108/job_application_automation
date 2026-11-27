"""Manual entry points for onboarding, retrieval, and reviewed operations."""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import sys
from pathlib import Path

import httpx
import psycopg
from pydantic import ValidationError

from .browser import Browser
from .filters import Filters
from .harness import Audit, Harness
from .models import Company, Custom, Strategy, StrategyStatus
from .net import Blocked, FetchError, PublicHttp
from .onboarding import Onboarding, verify_strategy
from .providers import BraveSearch, GeminiModel, OpenAIModel, TavilySearch
from .store import BusyError, Store
from .workflow import bounded_map, retrieve


def print_json(value, stream=None):
    print(json.dumps(value, indent=2, ensure_ascii=False, default=str), file=stream)


def required_env(name):
    value = os.environ.get(name)
    if not value:
        raise ValueError(f"set {name} before running this command")
    return value


def positive_integer(value):
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return number


def read_companies(path):
    companies = {}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if not reader.fieldnames:
            raise ValueError("company CSV needs a company column")
        headers = {name.strip().casefold(): name for name in reader.fieldnames}
        company_header = headers.get("company") or headers.get("name") or headers.get("company_name")
        if not company_header:
            raise ValueError("company CSV needs a company column")
        for row in reader:
            name = (row.get(company_header) or "").strip()
            if not name:
                continue
            try:
                company = Company(name=name, website=(row.get(headers.get("website")) or "").strip() or None)
            except ValidationError:
                raise ValueError(f"invalid company or website on CSV line {reader.line_num}") from None
            previous = companies.get(company.key)
            if previous and previous.website and company.website and company.website != previous.website:
                raise ValueError(f"conflicting official websites on CSV line {reader.line_num}")
            if not previous or company.website:
                companies[company.key] = company
    return list(companies.values())


async def onboard(args, store, http):
    companies = read_companies(args.csv)
    pending = []
    outcomes = []
    for company in companies:
        row = store.upsert_company(company)
        if row["onboarding_status"] in {"VERIFIED", "REVIEW"} and not args.refresh:
            response = {"company": company.name, "status": row["onboarding_status"], "skipped": True}
            if row.get("careers_url"):
                response["careers_url"] = row["careers_url"]
            outcomes.append(response)
        else:
            pending.append((row["id"], Company(name=company.name, website=row["website"])))
    if not pending:
        return outcomes
    tavily_key = os.environ.get("TAVILY_API_KEY")
    brave_key = os.environ.get("BRAVE_SEARCH_API_KEY")
    if not (tavily_key or brave_key or any(company.website for _, company in pending)):
        raise ValueError("add official websites to the CSV or set TAVILY_API_KEY for name-only lookup")
    gemini_key = os.environ.get("GEMINI_API_KEY")
    model_key = gemini_key or os.environ.get("OPENAI_API_KEY")
    if not model_key:
        raise ValueError("set GEMINI_API_KEY or OPENAI_API_KEY before onboarding")
    model_id = required_env("JOB_AUTOMATION_MODEL")
    async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=20) as client:
        model = GeminiModel(client, model_key, model_id) if gemini_key else OpenAIModel(client, model_key, model_id)
        search = None
        if tavily_key:
            search = TavilySearch(client, tavily_key)
        elif brave_key:
            search = BraveSearch(client, brave_key)
        audit = Audit(Path(os.environ.get("JOB_AUTOMATION_AUDIT", "audit.jsonl")))
        harness = Harness(model, audit)
        cache = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
        executable = os.environ.get("JOB_AUTOMATION_CHROMIUM")
        browser = Browser(http, Path(cache) if cache else None, Path(executable) if executable else None, audit=audit)
        onboarding = Onboarding(http, harness, search, browser)

        async def run(item):
            company_id, company = item
            result = await onboarding.run(company)
            store.save_onboarding(company_id, result)
            response = {"company": company.name, "status": result.status.value, "reason": result.reason}
            if result.careers_url:
                response["careers_url"] = result.careers_url
            if result.status == StrategyStatus.REVIEW:
                response["review"] = [strategy.digest_for(company_id) for strategy in result.strategies]
            else:
                response["platforms"] = [strategy.config.platform.value for strategy in result.strategies]
            return response

        return outcomes + await bounded_map(pending, min(args.workers, 8), run)


async def approve(args, store, http):
    rows = store.reviews(args.digest)
    if not rows:
        raise ValueError("no pending POST proposal matches that review digest")
    row = rows[0]
    strategy = Strategy.model_validate(row["strategy"])
    if not isinstance(strategy.config, Custom) or strategy.config.method != "POST":
        raise ValueError("review is not a custom POST")
    if strategy.digest_for(row["company_id"]) != args.digest:
        raise ValueError("proposal changed since review")
    await verify_strategy(http, strategy, approved_post=strategy.digest)
    store.approve(args.digest, row["company_id"], strategy)
    return {"company": row["company"], "status": "VERIFIED", "platform": "custom"}


def parser():
    root = argparse.ArgumentParser(prog="job-automation")
    subs = root.add_subparsers(dest="command", required=True)

    add = subs.add_parser("onboard", help="onboard companies from a CSV")
    add.add_argument("csv", type=Path)
    add.add_argument("--refresh", action="store_true", help="recheck previously onboarded companies")
    add.add_argument("--workers", type=positive_integer, default=3)

    fetch = subs.add_parser("retrieve", help="retrieve openings from verified sources")
    fetch.add_argument("--company")
    fetch.add_argument("--filters", type=Path, help="JSON file with hard constraints")
    fetch.add_argument("--workers", type=positive_integer, default=8)
    fetch.add_argument("--source-timeout", type=positive_integer, default=240, metavar="SECONDS")

    subs.add_parser("status", help="show onboarding and last retrieval results")
    subs.add_parser("post-reviews", help="show pending read-only POST strategy proposals")
    review = subs.add_parser("approve-post", help="verify and activate an explicitly reviewed read-only POST")
    review.add_argument("digest")

    applied = subs.add_parser("record-applied", help="record a job you already applied to")
    applied.add_argument("company")
    applied.add_argument("--requisition")
    applied.add_argument("--url")
    return root


async def execute(args):
    with Store(required_env("DATABASE_URL")) as store, store.command():
        if args.command == "status":
            return store.status()
        if args.command == "post-reviews":
            return store.reviews()
        if args.command == "record-applied":
            if not (args.requisition or args.url):
                raise ValueError("give a requisition ID or a job URL")
            company = Company(name=args.company)
            store.record_application(company, args.requisition, args.url)
            return {"company": company.name, "recorded": True}
        async with PublicHttp() as http:
            if args.command == "onboard":
                return await onboard(args, store, http)
            if args.command == "approve-post":
                return await approve(args, store, http)
            filters = Filters.model_validate_json(args.filters.read_bytes()) if args.filters else Filters()
            company_key = Company(name=args.company).key if args.company else None
            return await retrieve(store, http, filters, company_key,
                                  workers=min(args.workers, 16), source_timeout=args.source_timeout,
                                  progress=lambda message: print(message, file=sys.stderr, flush=True))


def main():
    args = parser().parse_args()
    try:
        result = asyncio.run(execute(args))
    except ValidationError:
        print("job-automation: invalid configuration", file=sys.stderr)
        return 1
    except psycopg.Error:
        print("job-automation: PostgreSQL operation failed. Check connectivity and database permissions.", file=sys.stderr)
        return 1
    except (ValueError, OSError, FetchError, Blocked, BusyError) as exc:
        print(f"job-automation: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    print_json(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
