# Agent instructions for the security posts platform

## Goal
Build a working demo of the security-post scheduling and shift management platform described in SPEC.md. The goal is a runnable product with Russian UI, synthetic data, role-based access, and schedule conflict detection.

## Rules
- Keep the code simple and understandable.
- Use Russian text in UI and docs.
- Use synthetic-only names and file names.
- Do not store secrets in git; use `.env.example` and environment variables.
- The system must be runnable locally with a small command set.
- Keep the data model extensible for future payroll and shift accounting.
- Prefer server-side enforcement of access rules.
- Record decisions with rationale in DECISIONS.md.

## Stack
- Python 3.11+
- FastAPI + Jinja2 + SQLite
- pytest for tests
- HTML/CSS only, no JS frameworks

## Deliverables
- SPEC.md unchanged
- PLAN.md with milestones and rationale
- PROGRESS.md with updates
- DECISIONS.md with the open questions and assumptions
- README.md with setup and demo login instructions
- working app under `app/`
- tests for scheduling rules and access control
