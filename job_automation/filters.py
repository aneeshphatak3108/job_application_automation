"""Conservative, deterministic checks for configured hard constraints."""

import re

from pydantic import Field

from .models import Model, Verdict


class Filters(Model):
    locations: list[str] = Field(default_factory=list)
    include_titles: list[str] = Field(default_factory=list)
    exclude_titles: list[str] = Field(default_factory=list)
    max_required_years: int | None = Field(default=None, ge=0, le=60)


def _words(value):
    return " " + " ".join(re.findall(r"[^\W_]+", value.casefold())) + " "


def _matches(value, terms):
    haystack = _words(value)
    return any(term.strip() and _words(term) in haystack for term in terms)


def filter_listing(job, filters: Filters, already_applied: bool):
    if already_applied:
        return Verdict.FAIL, ["already applied"]
    if _matches(job.title, filters.exclude_titles):
        return Verdict.FAIL, ["excluded title"]
    if filters.include_titles and not _matches(job.title, filters.include_titles):
        return Verdict.FAIL, ["title outside configured terms"]
    if filters.locations and (not job.location or not _matches(job.location, filters.locations)):
        if not job.location or _words(job.location).strip() in {
            "unspecified", "multiple locations", "various locations", "see description", "remote", "hybrid",
        }:
            return Verdict.UNKNOWN, ["location is ambiguous"]
        return Verdict.FAIL, ["location outside configured terms"]
    return Verdict.PASS, []


YEARS = re.compile(
    r"(?<![\d.])(?P<minimum>\d{1,2})(?:\s*(?:[-–—]|to)\s*\d{1,2})?\s*\+?\s*"
    r"years?\s*(?:of\s+)?(?:[\w-]+\s+){0,5}?experience\b", re.I,
)
MANDATORY = re.compile(r"\b(?:minimum|at least|required|must have|mandatory)\b", re.I)
PREFERRED = re.compile(r"\b(?:preferred|desirable|nice to have|a plus|bonus)\b", re.I)
REQUIREMENTS = re.compile(r"^(?:minimum |basic |required )?(?:requirements|qualifications|experience)\s*:?$", re.I)
OTHER_SECTION = re.compile(r"^(?:responsibilities|about|benefits|what we offer|job description)\s*:?$", re.I)


def filter_description(description, prior_verdict, reasons, filters: Filters):
    if not description:
        return Verdict.UNKNOWN, [*reasons, "description unavailable"]
    if filters.max_required_years is None:
        return prior_verdict, reasons
    minimums = []
    mandatory_section = False
    preferred_section = False
    ambiguous_alternative = False
    for line in description.splitlines():
        line = line.strip(" -•:\t")
        if PREFERRED.search(line) and len(line) < 70 and not YEARS.search(line):
            preferred_section = True
            mandatory_section = False
        elif REQUIREMENTS.fullmatch(line):
            mandatory_section = True
            preferred_section = False
        elif OTHER_SECTION.fullmatch(line):
            mandatory_section = preferred_section = False
        if (mandatory_section or MANDATORY.search(line)) and not (preferred_section or PREFERRED.search(line)):
            matches = list(YEARS.finditer(line))
            if matches:
                if re.search(r"\bor\b|equivalen", line, re.I):
                    ambiguous_alternative = True
                else:
                    minimums.extend(int(match["minimum"]) for match in matches)
    if minimums and max(minimums) > filters.max_required_years and not ambiguous_alternative:
        return Verdict.FAIL, [*reasons, f"requires at least {max(minimums)} years of experience"]
    if not minimums or ambiguous_alternative:
        return Verdict.UNKNOWN, [*reasons, "minimum required experience is ambiguous"]
    return prior_verdict, reasons
