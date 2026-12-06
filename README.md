# Constellarr metadata proxy

This standalone service accepts tokenless OMDb and TMDB metadata queries, so
Constellarr installations need no API keys of their own. Set the server's
environment variables `OMDB_API_KEY` (an OMDb credential) and `TMDB_API_KEY`
(a TMDB v3 API key). Each is optional, but at least one is required; requests for
a provider without a key return `503` with an explanation. Run one container with
a persistent volume mounted at `/data` behind an HTTPS reverse proxy. Build the
image with `docker build -t constellarr-omdb .`.

Set Constellarr's metadata URL to this service and leave the API key blank.
To test connectivity, request `/?i=tt0133093&plot=full` or `/tmdb/3/movie/603`.

## OMDb

OMDb queries use the service root, for example `/?i=tt0133093&plot=full` or
`/?s=matrix&type=movie`. Successful answers are cached for seven days and missing
titles for one hour. The server persists a UTC daily request budget across
restarts. Set `OMDB_DAILY_BUDGET` below the account allowance (default 900).

## TMDB

Requests under `/tmdb/3/` are forwarded to `https://api.themoviedb.org/3/` with the
server's key. Only these endpoints are available; everything else returns `404`.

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
Images are not proxied; load them from TMDB's image CDN (`https://image.tmdb.org/t/p/`).

## Caching and failures

SQLite caches answers across restarts, and concurrent identical requests share one
upstream lookup without blocking other requests. When an upstream rate limit,
budget exhaustion, or outage prevents a refresh, the last cached answer is served
even if it has expired; expired answers are kept for 30 days. Without a cached
answer the service returns `429` or `502` with an explanation.

## Install a published image

Download the Linux amd64 image archive and `SHA256SUMS` from the same
[GitHub release](https://github.com/IvanPopov200/constellarr-omdb-proxy/releases).
With `OMDB_API_KEY` and `TMDB_API_KEY` exported on the host, run the following commands, replacing
`VERSION` with the release tag.

```sh
sha256sum -c SHA256SUMS
docker load -i constellarr-omdb-proxy-linux-amd64.tar.gz
docker run -d --name omdb-proxy --restart unless-stopped \
  -p 127.0.0.1:8080:8080 -v omdb-cache:/data -e OMDB_API_KEY -e TMDB_API_KEY \
  constellarr-omdb-proxy:VERSION
```

Pull requests and pushes to main build and test the image. Pushing a version tag
starting with `v` also publishes the tested image and its checksum.
