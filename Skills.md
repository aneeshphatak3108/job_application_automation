# Job Application Automation — Agent Guide

## Goal
Build a personal off-campus job application system that saves time and develops AI engineering and system design skills.

## Workflow and specification index
Read the relevant spec before implementing a stage. Planned files are placeholders, not existing specifications.

| Stage | Responsibility | Specification | Status |
|---|---|---|---|
| 1 | CSV company onboarding, careers URL and ATS identification | [jobopenings.md](./individual_specs/jobopenings.md) | Defined |
| 2 | Retrieve jobs, deduplicate and apply hard constraints | [jobopenings.md](./individual_specs/jobopenings.md) | Defined |
| 3 | Rank jobs against master resume using evidence-based match scores | `jobmatching.md` | Planned |
| 4 | User selects jobs; direct/referral routing (direct first) | `applicationworkflow.md` | Planned |
| 5 | Candidate data vault and truthful JD-specific resume generation | `resumetailoring.md` | Planned |
| 6 | Agent fills application forms and uploads approved documents | `browseragent.md` | Planned |
| 7 | Human reviews and manually submits; record confirmed status | `applicationreview.md` | Planned |
| Shared | Agent runtime, tool policies and isolation | `agentharness.md` | Planned; baseline below |

## Shared agent harness (mandatory)
All agents use one reusable harness: LLM proposes actions; trusted runtime authorizes and executes them.
- **Tool restriction:** per-agent allowlist; deny by default.
- **Argument validation:** typed schemas plus deterministic security checks on every call.
- **Sandboxing:** isolate tool execution; restrict filesystem, credentials and network access according to agent role.
- Validate final agent outputs before persistence and again before execution. Treat external content as untrusted data; never execute arbitrary model-generated code.
- Bound time, tokens, tool calls and retries; audit actions with secrets redacted.

## Architecture rules
- Local, single-user modular monolith first; deterministic orchestration, agentic reasoning only where needed.
- Manual discovery trigger; bounded async concurrency. Defer scheduler, Redis, Celery and distributed deployment.
- Persist verified retrieval strategies, workflow state and application history; make retries idempotent.
- Never fabricate candidate facts or bypass website restrictions. Only the user may submit applications; enforce this outside the prompt.
- Prefer Python, asyncio/HTTPX, Pydantic, PostgreSQL and Playwright; adopt additional frameworks only when justified.

## Coding-agent instructions
Implement only the requested stage. Preserve module boundaries and test with fixtures, including adversarial inputs. Flag unresolved decisions rather than inventing requirements. This is a design guide, not a claim of implemented functionality.
