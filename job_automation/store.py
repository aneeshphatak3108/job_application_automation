"""PostgreSQL storage for verified sources, observations and application history."""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from dataclasses import dataclass

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .models import Company, Strategy
from .net import canonical_job_url

SCHEMA = """
CREATE TABLE IF NOT EXISTS companies (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    company_key text UNIQUE NOT NULL,
    name text NOT NULL,
    website text,
    careers_url text,
    onboarding_status text NOT NULL DEFAULT 'UNRESOLVED',
    onboarding_reason text,
    onboarded_at timestamptz
);
ALTER TABLE companies ADD COLUMN IF NOT EXISTS careers_url text;
CREATE TABLE IF NOT EXISTS sources (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    company_id bigint NOT NULL REFERENCES companies(id),
    source_key text NOT NULL,
    strategy jsonb NOT NULL,
    approved_post text,
    verified_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (company_id, source_key)
);
CREATE TABLE IF NOT EXISTS post_reviews (
    digest text PRIMARY KEY,
    company_id bigint NOT NULL REFERENCES companies(id),
    strategy jsonb NOT NULL,
    proposed_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS retrieval_runs (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_id bigint NOT NULL REFERENCES sources(id),
    started_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    status text NOT NULL DEFAULT 'running',
    issue text,
    observed_count integer
);
CREATE INDEX IF NOT EXISTS retrieval_runs_source_idx ON retrieval_runs (source_id, id DESC);
CREATE TABLE IF NOT EXISTS job_observations (
    source_id bigint NOT NULL REFERENCES sources(id),
    job_ref text NOT NULL,
    job jsonb NOT NULL,
    content_hash text NOT NULL,
    first_seen timestamptz NOT NULL DEFAULT now(),
    last_seen timestamptz NOT NULL DEFAULT now(),
    changed_at timestamptz NOT NULL DEFAULT now(),
    closed_at timestamptz,
    PRIMARY KEY (source_id, job_ref)
);
CREATE TABLE IF NOT EXISTS applications (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    company_id bigint NOT NULL REFERENCES companies(id),
    requisition_id text,
    canonical_url text,
    applied_at timestamptz NOT NULL DEFAULT now(),
    CHECK (requisition_id IS NOT NULL OR canonical_url IS NOT NULL)
);
CREATE UNIQUE INDEX IF NOT EXISTS applications_requisition_idx
ON applications (company_id, requisition_id) WHERE requisition_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS applications_url_idx
ON applications (company_id, canonical_url) WHERE canonical_url IS NOT NULL;
"""
LOCK_ID = 746259830020648725


@dataclass(frozen=True)
class Source:
    id: int
    company_id: int
    company: str
    strategy: dict
    approved_post: str | None


class BusyError(Exception):
    pass


class Store:
    def __init__(self, database_url: str):
        self.connection = psycopg.connect(database_url, autocommit=True, row_factory=dict_row, connect_timeout=5)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.connection.close()

    @contextmanager
    def command(self):
        row = self.connection.execute("SELECT pg_try_advisory_lock(%s) AS locked", (LOCK_ID,)).fetchone()
        if not row["locked"]:
            raise BusyError("another job automation command is running")
        try:
            with self.connection.transaction():
                self.connection.execute(SCHEMA)
            yield
        finally:
            self.connection.execute("SELECT pg_advisory_unlock(%s)", (LOCK_ID,))

    def upsert_company(self, company: Company):
        return self.connection.execute(
            """
            INSERT INTO companies (company_key, name, website) VALUES (%s, %s, %s)
            ON CONFLICT (company_key) DO UPDATE SET name = EXCLUDED.name,
                website = COALESCE(EXCLUDED.website, companies.website)
            RETURNING id, website, careers_url, onboarding_status
            """, (company.key, company.name, company.website),
        ).fetchone()

    def save_onboarding(self, company_id, result):
        with self.connection.transaction():
            for strategy in result.strategies:
                if result.status == "REVIEW":
                    self.connection.execute(
                        """
                        INSERT INTO post_reviews (digest, company_id, strategy) VALUES (%s, %s, %s)
                        ON CONFLICT (digest) DO NOTHING
                        """, (strategy.digest_for(company_id), company_id, Jsonb(strategy.model_dump(mode="json"))),
                    )
                else:
                    self._save_source(company_id, strategy, None)
            self.connection.execute(
                """
                UPDATE companies SET onboarding_status = %s, onboarding_reason = %s,
                    careers_url = COALESCE(%s, careers_url), onboarded_at = now()
                WHERE id = %s
                """, (result.status.value, result.reason, result.careers_url, company_id),
            )

    def _save_source(self, company_id, strategy, approved_post):
        self.connection.execute(
            """
            INSERT INTO sources (company_id, source_key, strategy, approved_post)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (company_id, source_key) DO UPDATE SET strategy = EXCLUDED.strategy,
                approved_post = EXCLUDED.approved_post, verified_at = now()
            """, (company_id, strategy.source_key, Jsonb(strategy.model_dump(mode="json")), approved_post),
        )

    def reviews(self, digest=None):
        return self.connection.execute(
            """
            SELECT digest, company_id, name AS company, strategy
            FROM post_reviews JOIN companies ON companies.id = company_id
            WHERE (%s::text IS NULL OR digest = %s)
            ORDER BY proposed_at
            """, (digest, digest),
        ).fetchall()

    def approve(self, digest, company_id, strategy: Strategy):
        with self.connection.transaction():
            self._save_source(company_id, strategy, strategy.digest)
            self.connection.execute("DELETE FROM post_reviews WHERE digest = %s", (digest,))
            self.connection.execute(
                """
                UPDATE companies SET onboarding_status = 'VERIFIED', onboarding_reason = NULL, onboarded_at = now()
                WHERE id = %s
                """, (company_id,),
            )

    def sources(self, company_key=None):
        rows = self.connection.execute(
            """
            SELECT sources.id, company_id, name AS company, strategy, approved_post
            FROM sources JOIN companies ON companies.id = company_id
            WHERE (%s::text IS NULL OR company_key = %s)
            ORDER BY sources.id
            """, (company_key, company_key),
        ).fetchall()
        return [Source(**row) for row in rows]

    def start_retrieval(self, source_id):
        with self.connection.transaction():
            self.connection.execute(
                """
                UPDATE retrieval_runs SET status = 'interrupted', finished_at = now(), issue = 'run interrupted'
                WHERE source_id = %s AND status = 'running'
                """, (source_id,),
            )
            return self.connection.execute(
                "INSERT INTO retrieval_runs (source_id) VALUES (%s) RETURNING id", (source_id,),
            ).fetchone()["id"]

    def save_retrieval(self, source_id, run_id, listing):
        with self.connection.transaction():
            existing = self.connection.execute(
                """
                SELECT job_ref, job ->> 'description' AS description
                FROM job_observations
                WHERE source_id = %s AND job_ref = ANY(%s::text[])
                """, (source_id, [job.ref for job in listing.jobs if job.description is None]),
            ).fetchall()
            previous = {row["job_ref"]: row["description"] for row in existing}
            rows = []
            for job in listing.jobs:
                document = job.model_dump(mode="json")
                if document["description"] is None:
                    document["description"] = previous.get(job.ref)
                content = {key: item for key, item in document.items() if key not in {"verdict", "reasons"}}
                digest = hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()
                rows.append((source_id, job.ref, Jsonb(document), digest))
            with self.connection.cursor() as cursor:
                cursor.executemany(
                    """
                    INSERT INTO job_observations (source_id, job_ref, job, content_hash)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (source_id, job_ref) DO UPDATE SET
                        job = EXCLUDED.job, last_seen = now(), closed_at = NULL,
                        changed_at = CASE WHEN job_observations.content_hash <> EXCLUDED.content_hash
                            THEN now() ELSE job_observations.changed_at END,
                        content_hash = EXCLUDED.content_hash
                    """, rows,
                )
            if listing.complete:
                self.connection.execute(
                    """
                    UPDATE job_observations SET closed_at = now()
                    WHERE source_id = %s AND closed_at IS NULL AND NOT (job_ref = ANY(%s::text[]))
                    """, (source_id, [job.ref for job in listing.jobs]),
                )
            status = "complete" if listing.complete else "partial" if rows else "failed"
            self.connection.execute(
                """
                UPDATE retrieval_runs SET finished_at = now(), status = %s, issue = %s, observed_count = %s
                WHERE id = %s
                """, (status, listing.issue, len(rows), run_id),
            )
        return status

    def record_application(self, company: Company, requisition, url):
        requisition, url = requisition or None, canonical_job_url(url) if url else None
        company_id = self.upsert_company(company)["id"]
        # Keep each independently matchable alias even if the other already exists.
        with self.connection.transaction():
            for req, canonical in ((requisition, None), (None, url)):
                if req or canonical:
                    self.connection.execute(
                        """
                        INSERT INTO applications (company_id, requisition_id, canonical_url)
                        VALUES (%s, %s, %s) ON CONFLICT DO NOTHING
                        """, (company_id, req, canonical),
                    )

    def application_keys(self):
        keys = set()
        for row in self.connection.execute("SELECT company_id, requisition_id, canonical_url FROM applications"):
            if row["requisition_id"]:
                keys.add((row["company_id"], "requisition", row["requisition_id"].casefold()))
            if row["canonical_url"]:
                keys.add((row["company_id"], "url", row["canonical_url"]))
        return keys

    def status(self):
        return self.connection.execute(
            """
            SELECT c.name AS company, c.onboarding_status, c.onboarding_reason,
                s.id AS source_id, s.strategy -> 'config' ->> 'platform' AS platform,
                COALESCE(s.strategy -> 'board' ->> 'careers_url', c.careers_url) AS careers_url,
                r.status AS retrieval_status, r.issue AS retrieval_issue, r.observed_count
            FROM companies c LEFT JOIN sources s ON s.company_id = c.id
            LEFT JOIN LATERAL (
                SELECT status, issue, observed_count FROM retrieval_runs WHERE source_id = s.id
                ORDER BY id DESC LIMIT 1
            ) r ON TRUE
            ORDER BY c.company_key, s.id
            """,
        ).fetchall()
