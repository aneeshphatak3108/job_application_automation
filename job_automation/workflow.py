"""On-demand retrieval with bounded workers and source-level completeness."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from pydantic import ValidationError

from .adapters import Listing, adapter_for
from .filters import Filters, filter_description, filter_listing
from .models import Job, Strategy, Verdict
from .net import Blocked, FetchError, canonical_job_url
from .store import Source


async def bounded_map(items, workers, operation):
    iterator = iter(enumerate(items))
    result = [None] * len(items)

    async def work():
        for index, item in iterator:
            result[index] = await operation(item)

    async with asyncio.TaskGroup() as tasks:
        for _ in range(min(len(items), workers)):
            tasks.create_task(work())
    return result


@dataclass
class Observation:
    source: Source
    job: Job
    adapter: object


def identity(item: Observation):
    result = [(item.source.company_id, "url", canonical_job_url(item.job.url))]
    if item.job.requisition_id:
        result.append((item.source.company_id, "requisition", item.job.requisition_id.casefold()))
    return result


def group_duplicates(items):
    groups = []
    aliases = {}
    for item in items:
        keys = identity(item)
        matches = {aliases[key] for key in keys if key in aliases}
        if matches:
            index = min(matches)
            group, group_keys = groups[index]
            for other in matches - {index}:
                members, other_keys = groups[other]
                group.extend(members)
                group_keys.update(other_keys)
                groups[other] = ([], set())
        else:
            index = len(groups)
            group, group_keys = [], set()
            groups.append((group, group_keys))
        group.append(item)
        group_keys.update(keys)
        for key in group_keys:
            aliases[key] = index
    return [(group, keys) for group, keys in groups if group]


async def retrieve(store, http, filters: Filters, company_key=None, *, workers=8, source_timeout=240, progress=None):
    sources = store.sources(company_key)
    applied = store.application_keys()
    runs = {source.id: store.start_retrieval(source.id) for source in sources}

    async def get_list(source):
        if progress:
            progress(f"Fetching listings for {source.company}")
        try:
            strategy = Strategy.model_validate(source.strategy)
            adapter = adapter_for(http, strategy, approved_post=source.approved_post)

            def report_page(page, count, total):
                target = f" of {total} reported" if total is not None else ""
                progress(f"{source.company}: page {page}, {count}{target} listings")

            listing = await adapter.get_all_jobs(deadline=source_timeout, progress=report_page if progress else None)
            if progress:
                progress(f"{source.company}: received {len(listing.jobs)} listings")
            return adapter, listing
        except (ValidationError, Blocked, ValueError):
            return None, Listing([], False, "stored strategy failed validation")

    batches = await bounded_map(sources, workers, get_list)
    items = [
        Observation(source, job, adapter)
        for source, (adapter, listing) in zip(sources, batches)
        for job in listing.jobs
    ]

    async def evaluate(duplicate_group):
        group, keys = duplicate_group
        matching = []
        for item in group:
            verdict, reasons = filter_listing(item.job, filters, bool(keys & applied))
            item.job.verdict, item.job.reasons = verdict, reasons
            if verdict != Verdict.FAIL:
                matching.append(item)
        matching.sort(key=lambda item: item.job.verdict != Verdict.PASS)
        if not matching:
            return None
        selected = matching[0]
        description = None
        for item in matching:
            try:
                async with asyncio.timeout(40):
                    description = await item.adapter.get_job_details(item.job)
                selected = item
                break
            except (FetchError, Blocked, ValueError, TypeError, TimeoutError):
                continue
        for item in matching:
            item.job.description = description
            item.job.verdict, item.job.reasons = filter_description(
                description, item.job.verdict, item.job.reasons, filters,
            )
        if selected.job.verdict == Verdict.FAIL:
            return None
        return {"company": selected.source.company, **selected.job.model_dump(mode="json")}

    groups = group_duplicates(items)
    processed = 0

    async def evaluate_with_progress(group):
        nonlocal processed
        result = await evaluate(group)
        processed += 1
        if progress and (processed % 50 == 0 or processed == len(groups)):
            progress(f"Processed {processed}/{len(groups)} job groups")
        return result

    if progress and groups:
        progress(f"Filtering and fetching job descriptions for {len(groups)} job groups")
    jobs = await bounded_map(groups, workers * 2, evaluate_with_progress)
    summaries = []
    for source, (_, listing) in zip(sources, batches):
        status = store.save_retrieval(source.id, runs[source.id], listing)
        missing_details = sum(job.verdict == Verdict.UNKNOWN and not job.description for job in listing.jobs)
        summaries.append({
            "company": source.company, "source_id": source.id, "status": status,
            "observed": len(listing.jobs), "issue": listing.issue, "missing_details": missing_details,
        })
    return {"sources": summaries, "jobs": [job for job in jobs if job is not None]}
