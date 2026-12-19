# Constellarr Cloud (omdb-proxy)

Hosted metadata (OMDb/TMDB), AI, error reporting, and usage statistics service for
Constellarr installations.

## Issue tracking

- Tasks and bugs live in Plane (workspace `constellarr`, project `Constellarr` / `CONST`),
  tagged `omdb-proxy`.
- Use `ready` for issues clear enough to start without asking and `needs-input` when an
  owner decision is needed. Move an issue to `In Progress` when starting, reference the
  issue ID (e.g. `CONST-12`) in commits or PRs when relevant, and move it to `Done` with
  a comment linking the change after merging.

## Repository workflow

- Start each feature or fix on a plain, descriptive branch from the latest `main`,
  make focused commits, and push progress to the remote.
- Keep provider credentials, admin tokens, temporary plans, and scratch notes untracked.
- No assistant, model, or tool attribution in repository content, commits, pull
  requests, release notes, or branch names.
