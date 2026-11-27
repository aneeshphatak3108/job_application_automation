"""Persisted configuration and the normalized job interface."""

from __future__ import annotations

import hashlib
import json
import re
from enum import StrEnum
from typing import Annotated, Literal
from urllib.parse import parse_qsl, urlsplit

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from .net import SENSITIVE_KEY, public_url

Slug = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$")]
Key = Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_.-]{0,79}$")]
Path = Annotated[str, StringConstraints(pattern=r"^([A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)*)?$", max_length=160)]
Scalar = str | int | float | bool | None
PUBLIC_JOB_STATES = {"public", "published", "active", "open", "live"}


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)


class Platform(StrEnum):
    WORKDAY = "workday"
    GREENHOUSE = "greenhouse"
    LEVER = "lever"
    ASHBY = "ashby"
    AVATURE = "avature"
    TALENTBREW_HTML = "talentbrew_html"
    JOB_JSON = "job_json"
    JOB_XML = "job_xml"
    JOBPOSTING_SITEMAP = "jobposting_sitemap"
    CUSTOM = "custom"
    UNKNOWN = "unknown"


class StrategyStatus(StrEnum):
    VERIFIED = "VERIFIED"
    UNRESOLVED = "UNRESOLVED"
    UNSUPPORTED = "UNSUPPORTED"
    REVIEW = "REVIEW"


class Verdict(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    UNKNOWN = "UNKNOWN"


def company_words(name):
    words = re.findall(r"[a-z0-9]+", name.casefold())
    legal_suffixes = {"inc", "ltd", "limited", "llc", "corp", "corporation", "plc", "pvt", "gmbh"}
    while words and words[-1] in legal_suffixes:
        words.pop()
    return words


class Company(Model):
    name: str = Field(min_length=1, max_length=180)
    website: str | None = None

    @field_validator("website")
    @classmethod
    def validate_website(cls, value):
        return public_url(value) if value else None

    @property
    def key(self):
        return " ".join(self.name.casefold().split())


class Board(Model):
    careers_url: str
    official_url: str

    @field_validator("careers_url", "official_url")
    @classmethod
    def validate_urls(cls, value):
        return public_url(value)


class Workday(Model):
    platform: Literal[Platform.WORKDAY] = Platform.WORKDAY
    host: str
    tenant: Slug
    site: Slug

    @field_validator("host")
    @classmethod
    def validate_host(cls, value):
        value = value.lower()
        if not re.fullmatch(r"(?:[a-z0-9-]+\.){1,2}(?:myworkdayjobs\.com|myworkdaysite\.com)", value):
            raise ValueError("unrecognized Workday host")
        return value


class Greenhouse(Model):
    platform: Literal[Platform.GREENHOUSE] = Platform.GREENHOUSE
    board: Slug


class Lever(Model):
    platform: Literal[Platform.LEVER] = Platform.LEVER
    board: Slug
    region: Literal["global", "eu"] = "global"


class Ashby(Model):
    platform: Literal[Platform.ASHBY] = Platform.ASHBY
    board: Slug


class Pagination(Model):
    mode: Literal["offset", "page", "cursor"]
    parameter: Key
    limit_parameter: Key | None = None
    size: int = Field(default=20, ge=1, le=100)
    start: int = Field(default=0, ge=0, le=1)
    next_cursor: Path | None = None
    total: Path | None = None

    @model_validator(mode="after")
    def validate_pagination(self):
        keys = [self.parameter, self.limit_parameter]
        if any(key and SENSITIVE_KEY.search(key) for key in keys):
            raise ValueError("credential-like pagination parameter")
        if self.parameter == self.limit_parameter:
            raise ValueError("pagination parameter conflicts with limit")
        if (self.mode == "cursor") != (self.next_cursor is not None):
            raise ValueError("cursor mode requires a next_cursor path")
        if self.mode != "page" and self.start != 0:
            raise ValueError("only page mode supports a nonzero starting position")
        return self


class Fields(Model):
    title: Path
    url: Path
    id: Path | None = None
    requisition: Path | None = None
    location: Path | None = None
    posted_at: Path | None = None
    description: Path | None = None
    application_url: Path | None = None


class Detail(Model):
    url_template: str
    description: Path

    @field_validator("url_template")
    @classmethod
    def validate_template(cls, value):
        if value.count("{id}") != 1 or "{" in value.replace("{id}", "") or "}" in value.replace("{id}", ""):
            raise ValueError("detail template needs exactly one {id} path segment")
        normalized = public_url(value.replace("{id}", "JOBS_ID_MARKER"), require_https=True)
        if "JOBS_ID_MARKER" not in urlsplit(normalized).path.split("/"):
            raise ValueError("detail id must occupy a path segment")
        return normalized.replace("JOBS_ID_MARKER", "{id}")


class Custom(Model):
    platform: Literal[Platform.CUSTOM] = Platform.CUSTOM
    url: str
    method: Literal["GET", "POST"] = "GET"
    body: dict[Key, Scalar] | None = None
    records: Path
    fields: Fields
    pagination: Pagination | None = None
    detail: Detail | None = None

    @field_validator("url")
    @classmethod
    def validate_url(cls, value):
        return public_url(value, require_https=True)

    @model_validator(mode="after")
    def validate_config(self):
        if (self.method == "POST") != (self.body is not None):
            raise ValueError("only POST requires a body")
        query = urlsplit(self.url).query
        params = parse_qsl(query, keep_blank_values=True)
        if len(params) != len(dict(params)):
            raise ValueError("repeated custom query parameters are unsupported")
        if self.body is not None and (
            any(SENSITIVE_KEY.search(key) for key in self.body)
            or len(json.dumps(self.body)) > 2048
        ):
            raise ValueError("unsafe POST body")
        if not (self.fields.description or self.detail):
            raise ValueError("a description mapping or detail endpoint is required")
        if self.detail and self.fields.id is None:
            raise ValueError("the detail endpoint requires an explicit ID mapping")
        if not self.fields.title or not self.fields.url or self.detail and not self.detail.description:
            raise ValueError("job record field paths must address properties")
        return self


AVATURE_LISTING_PATH = re.compile(r"/(?:[A-Za-z]{2}[-_][A-Za-z]{2}/)?[A-Za-z0-9_-]+/SearchJobs/?", re.I)


class Avature(Model):
    platform: Literal[Platform.AVATURE] = Platform.AVATURE
    listings_url: str

    @field_validator("listings_url")
    @classmethod
    def validate_url(cls, value):
        parsed = urlsplit(public_url(value, require_https=True))
        if not AVATURE_LISTING_PATH.fullmatch(parsed.path):
            raise ValueError("expected an Avature SearchJobs URL")
        return parsed._replace(path=parsed.path.rstrip("/"), query="", fragment="").geturl()


class TalentBrewHTML(Model):
    platform: Literal[Platform.TALENTBREW_HTML] = Platform.TALENTBREW_HTML
    listings_url: str
    employer: str = Field(min_length=1, max_length=180)

    @field_validator("listings_url")
    @classmethod
    def validate_url(cls, value):
        parsed = urlsplit(public_url(value, require_https=True))
        if parsed.query or not re.fullmatch(r"/(?:[a-z]{2}(?:-[a-z]{2})?/)?search-jobs/?", parsed.path, re.I):
            raise ValueError("expected an unfiltered TalentBrew jobs page")
        return parsed.geturl()


class JobJSON(Model):
    platform: Literal[Platform.JOB_JSON] = Platform.JOB_JSON
    listings_url: str
    feed_url: str
    employer: str = Field(min_length=1, max_length=180)
    detail_host: str
    records: Path
    total: Path
    fields: Fields
    status: Path | None = None
    public_status: Literal["public", "published", "active", "open", "live"] | None = None

    @field_validator("listings_url", "feed_url")
    @classmethod
    def validate_url(cls, value):
        return public_url(value, require_https=True)

    @field_validator("detail_host")
    @classmethod
    def validate_host(cls, value):
        parsed = urlsplit(public_url(f"https://{value}/", require_https=True))
        if parsed.path != "/" or parsed.query or parsed.netloc != value:
            raise ValueError("expected a public job-detail hostname")
        return value

    @model_validator(mode="after")
    def validate_source(self):
        listing = urlsplit(self.listings_url)
        if listing.query or listing.netloc != urlsplit(self.feed_url).netloc or self.listings_url == self.feed_url:
            raise ValueError("expected unfiltered listings and a same-host feed")
        if (self.status is None) != (self.public_status is None) or self.status == "":
            raise ValueError("status filtering requires a public status value and field")
        if not self.fields.title or not self.fields.url or not self.total:
            raise ValueError("job fields and total must address properties")
        return self


class JobXML(Model):
    platform: Literal[Platform.JOB_XML] = Platform.JOB_XML
    listings_url: str
    feed_url: str
    employer: str = Field(min_length=1, max_length=180)

    @field_validator("listings_url", "feed_url")
    @classmethod
    def validate_url(cls, value):
        return public_url(value, require_https=True)

    @model_validator(mode="after")
    def validate_source(self):
        listing = urlsplit(self.listings_url)
        if listing.query or listing.netloc != urlsplit(self.feed_url).netloc or self.listings_url == self.feed_url:
            raise ValueError("expected an unfiltered listing and advertised XML feed on the same host")
        return self


class JobPostingSitemap(Model):
    platform: Literal[Platform.JOBPOSTING_SITEMAP] = Platform.JOBPOSTING_SITEMAP
    listings_url: str
    sitemap_url: str
    employer: str = Field(min_length=1, max_length=180)

    @field_validator("listings_url", "sitemap_url")
    @classmethod
    def validate_url(cls, value):
        return public_url(value, require_https=True)

    @model_validator(mode="after")
    def validate_source(self):
        listing = urlsplit(self.listings_url)
        sitemap = urlsplit(self.sitemap_url)
        if listing.netloc != sitemap.netloc or listing.query or sitemap.query or listing.path == "/":
            raise ValueError("expected a job listing and sitemap on the same host")
        return self


Config = Annotated[
    Workday | Greenhouse | Lever | Ashby | Avature | TalentBrewHTML | JobJSON | JobXML | JobPostingSitemap | Custom,
    Field(discriminator="platform"),
]


class Strategy(Model):
    version: Literal[1] = 1
    board: Board
    config: Config
    evidence: list[str] = Field(min_length=1, max_length=12)

    @field_validator("evidence")
    @classmethod
    def validate_evidence(cls, values):
        return [public_url(value) for value in values]

    @property
    def source_key(self):
        config = self.config
        if isinstance(config, Custom):
            parts = urlsplit(config.url)
            query = dict(parse_qsl(parts.query, keep_blank_values=True))
            body = dict(config.body) if config.body is not None else None
            if config.pagination:
                paged = body if body is not None else query
                paged.pop(config.pagination.parameter, None)
                paged.pop(config.pagination.limit_parameter, None)
            scope = (config.method, parts.netloc, parts.path, query, body)
            encoded = json.dumps(scope, sort_keys=True, separators=(",", ":"))
            return "custom:" + hashlib.sha256(encoded.encode()).hexdigest()
        return json.dumps(config.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))

    @property
    def digest(self):
        encoded = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode()).hexdigest()

    def digest_for(self, company_id):
        return hashlib.sha256(f"{company_id}:{self.digest}".encode()).hexdigest()


class Job(Model):
    ref: str = Field(min_length=1, max_length=2048)
    title: str = Field(min_length=1, max_length=500)
    url: str
    requisition_id: str | None = Field(default=None, max_length=160)
    location: str | None = Field(default=None, max_length=1000)
    application_url: str | None = None
    description: str | None = Field(default=None, max_length=160_000)
    metadata: dict[str, str | int | bool] = Field(default_factory=dict)
    verdict: Verdict = Verdict.UNKNOWN
    reasons: list[str] = Field(default_factory=list)

    @field_validator("url", "application_url")
    @classmethod
    def validate_urls(cls, value):
        return public_url(value) if value is not None else None
