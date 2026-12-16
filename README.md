# Constellarr Cloud

This service runs separately from Constellarr on the operator's infrastructure.
An installation can opt into hosted metadata, AI, error reporting and usage
statistics. The original metadata proxy URLs remain available during migration.

## Deployment

Set the server's environment variables `OMDB_API_KEY` (an OMDb credential) and `TMDB_API_KEY`
(a TMDB v3 API key). Configure at least one provider. Requests for
a provider without a key return `503` with an explanation. Run one container with
a persistent volume mounted at `/data` behind an HTTPS reverse proxy. Build the
image with `docker build -t constellarr-omdb .`.

Use local storage for SQLite, keep one Gunicorn worker for request coalescing,
and back up the volume before upgrading. Existing cache databases are upgraded
on startup. Keep provider credentials and the admin token in runtime secrets.

| Variable | Effect |
| --- | --- |
| `CLOUD_ADMIN_TOKEN` | Enables the admin API. Use a unique random token of 32–256 printable ASCII characters without spaces. |
| `CLOUD_AI_URL` | Optional OpenAI-compatible API base ending in `/v1`. HTTPS is required except on loopback. |
| `CLOUD_AI_MODEL`, `CLOUD_AI_KEY` | Model and optional provider credential. AI requires a URL and model. |
| `CLOUD_AI_DAILY`, `CLOUD_AI_PER_INSTALL` | Initial daily provider call limits, default 1,000 globally and 20 per installation. Set `CLOUD_AI_DAILY=unlimited` to enforce only the per-installation limit. The database retains subsequent dashboard changes. |
| `CLOUD_SIGNUPS_DAILY` | Global enrollment cap, default 10,000 per UTC day. |
| `CLOUD_METADATA_DAILY` | Metadata calls per enrolled installation per UTC day, default 20,000. |
| `CLOUD_LEGACY_METADATA` | Set to `0` to disable tokenless `/` and `/tmdb/3/…` after existing clients migrate. |
| `CACHE_DB` | SQLite path, default `/data/cache.sqlite`. |

Set `CONSTELLARR_CLOUD_URL` in the Constellarr app to this service's public
HTTPS origin. The app enrolls from setup or Settings → Connections. Legacy
clients can use the origin as their metadata URL with an empty API key.
Legacy calls share the upstream budgets and cache, bypass installation limits,
and are excluded from Cloud request metrics.

At the reverse proxy, enforce HTTPS, set request and connection limits, and
rate-limit new installations and provider requests per source. Enrollment is
public, so one caller can generate multiple credentials. Limit access to
`/admin/` and `/v1/admin/` to trusted operators. Avoid recording addresses,
authorization headers, query strings or request bodies in access logs. Set
a hard spend limit with the AI provider and verify its data policy and the
metadata providers' terms before offering access.

### Cloudflare Workers AI

Set `CLOUD_AI_URL` to `https://api.cloudflare.com/client/v4/accounts/<account_id>/ai/v1`
and `CLOUD_AI_MODEL` to `@cf/google/gemma-4-26b-a4b-it`. Use a dedicated
Workers AI Read token for `CLOUD_AI_KEY`. Restrict it to the server's outbound
address when stable. This model uses a JSON schema for each task and disables
thinking so short diagnoses fit the output limit.

Set daily and per-installation limits before enabling traffic. On existing
databases, change both in the operator dashboard. The limits count requests.
Cloudflare measures usage in Neurons, so check the account's
[Workers AI allocation](https://developers.cloudflare.com/workers-ai/platform/pricing/)
and any other workloads sharing it.

## Operator dashboard

Open `/admin/` and enter the admin token. It stays in the page's memory.
Review daily usage, service health, cache hits, AI tokens reported by the
provider, app versions, platform counts, and failures grouped by version and
code. Search by an installation ID to revoke its credential and remove its
records. Change AI limits without restarting under **Edit AI limits**.
An unlimited global quota (`"aiDaily": null` in the admin API) keeps counting
provider calls and enforcing the numeric per-installation limit. Set either
limit to zero to pause new calls. Cached guidance remains available. Daily
counts reset at midnight UTC.

Activity counts unique enrolled installations with an accepted request each
UTC day. New and active counts exclude deleted installations. Service totals
include authenticated metadata and AI requests and upstream errors. Download
counts sum the latest analytics snapshots, so they can span more than the
selected chart period. The most recent 50 installations and top 100 issue
groups and versions are shown.

## Client API

Use `Authorization: Bearer <installation token>` with a cryptographically random
32-byte token encoded as 64 lowercase hex characters. Only the app stores the
token. The server stores its digest and generates a separate public ID. Send
JSON bodies with `Content-Type: application/json` and a length up to 8 KiB.

| Request | Behavior |
| --- | --- |
| `PUT /v1/installation` | Enroll or update with `{"policy":1,"version":"1.0","diagnostics":false,"analytics":false,"ai":false}`. Returns `aiAvailable`. |
| `DELETE /v1/installation` | Revoke this token and remove installation records. Safe to repeat. |
| `GET /v1/metadata/`, `GET /v1/metadata/tmdb/3/…` | Authenticated equivalents of the legacy routes below. |
| `POST /v1/report` | Provide `id` (32 random lowercase hex characters), `version` and at least one opted-in field. Retry with the same ID. |
| `POST /v1/recommendations` | AI requires `genres` (up to 10 names of at most 40 characters), `mediaType` (movie, tv, music or any), and `count` (1–10). Returns `candidates`. |
| `POST /v1/diagnosis` | AI and diagnostics must both be enabled. Send `{"code":"timeout"}` to receive `advice` shared by error code. |

Reports accept `errors`, a list of fixed code/count pairs for diagnostics, and
`platform`, an OS, architecture and completed/failed download snapshot for
analytics. Unknown fields, free-form messages and unsupported codes are rejected.
See [the fixed code list](hosted_ai.py) and [request examples](test_proxy.py).
Reports are limited to 1,440 unique batches per installation per UTC day.
AI tasks use server-controlled prompts and model settings. An upstream attempt
reserves quota even when it fails. A response of 401 indicates invalid or
revoked access, 403 a missing opt-in, 429 a limit and 503 a disabled provider.

## Data handling

- Cloud keeps the token digest, current choices and policy version, acceptance and
  usage dates, and last reported app version until the installation is removed.
  Revocation retains only a blocked token digest to reject replay, plus shared
  caches and aggregate service counters.
- Disabling diagnostics deletes that installation's error counts. Disabling
  analytics deletes its latest platform snapshot. Error counts, platform
  snapshots, report deduplication IDs, daily activity and aggregate service
  counters expire after at most 30 UTC days. Cleanup runs on the first API
  request of a new UTC day.
- The AI provider receives the task's error code or genre names, count and
  media type. Cloud stores no AI prompts, recommendation results, genre lists
  or IP addresses. Shared diagnosis advice expires after seven UTC days.
- Metadata providers receive normalized searches and title IDs. The shared
  cache contains query keys and responses without installation IDs. See the
  freshness and fallback periods below. Apply a matching expiry policy to
  your own backups and logs.

## OMDb

OMDb queries use the service root, for example `/?i=tt0133093&plot=full` or
`/?s=matrix&type=movie`. Successful answers are cached for seven days and missing
titles for one hour. The server persists a UTC daily request budget across
restarts. Set `OMDB_DAILY_BUDGET` below the account allowance (default 900).

## TMDB

Requests under `/tmdb/3/` are forwarded to `https://api.themoviedb.org/3/` with the
server's key. Only these endpoints are available. Everything else returns `404`.

| Endpoints | Cache lifetime |
| --- | --- |
| `trending/{all,movie,tv,person}/{day,week}`, `movie/{popular,top_rated,upcoming,now_playing}`, `tv/{popular,top_rated,on_the_air}`, `discover/{movie,tv}` (including watch-provider filters), `watch/providers/{movie,tv,regions}` | 3 hours |
| `movie/{id}`, `tv/{id}`, `find/{external_id}` | 2 days |
| `collection/{id}`, `person/{id}`, `person/{id}/combined_credits` | 7 days |
| `search/{movie,tv,multi,person,collection}` | 1 day |

`append_to_response` is accepted on movie and TV details only, with `videos`,
`credits`, `images`, `recommendations`, `similar`, `keywords`, `release_dates`,
`content_ratings`, and `external_ids`. TMDB not-found answers are cached for one
hour. Cache keys use the normalized path and sorted query without `api_key`.
Upstream calls are limited to 20 per second, below TMDB's per-IP limit.
Images are not proxied. Load them from TMDB's image CDN (`https://image.tmdb.org/t/p/`).

## Caching and failures

SQLite caches answers across restarts, and concurrent identical requests share one
upstream lookup without blocking other requests. When an upstream rate limit,
budget exhaustion, or outage prevents a refresh, the last cached answer is served
even if it has expired. Expired answers are kept for 30 days. Without a cached
answer the service returns `429` or `502` with an explanation.

## Install a published image

Download the Linux amd64 image archive and `SHA256SUMS` from the same
[GitHub release](https://github.com/IvanPopov200/constellarr-omdb-proxy/releases).
Export the chosen environment variables above on the host. Run these commands, replacing
`VERSION` with the release tag.

```sh
sha256sum -c SHA256SUMS
docker load -i constellarr-omdb-proxy-linux-amd64.tar.gz
docker run -d --name omdb-proxy --restart unless-stopped \
  -p 127.0.0.1:8080:8080 -v omdb-cache:/data -e OMDB_API_KEY -e TMDB_API_KEY -e CLOUD_ADMIN_TOKEN \
  -e CLOUD_AI_URL -e CLOUD_AI_MODEL -e CLOUD_AI_KEY \
  constellarr-omdb-proxy:VERSION
```

Pull requests and pushes to main build and test the image. Pushing a version tag
starting with `v` also publishes the tested image and its checksum.
