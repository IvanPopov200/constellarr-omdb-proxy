# Constellarr OMDb proxy

This standalone service accepts tokenless OMDb movie and TV metadata queries.
Set the server's environment variable `OMDB_API_KEY` to an OMDb credential.
Run one container with a persistent volume mounted at `/data` behind an HTTPS
reverse proxy. Build the image with `docker build -t constellarr-omdb .`.

Set Constellarr's metadata URL to this service and leave the API key blank.
To test connectivity, request `/?i=tt0133093&plot=full`.

SQLite caches successful queries for seven days and missing titles for one hour.
Concurrent identical requests share one upstream lookup. The server persists a
UTC daily request budget across restarts. Set `OMDB_DAILY_BUDGET` below the
account allowance (default 900). Cached answers remain available after exhaustion.

## Install a published image

Download the Linux amd64 image archive and `SHA256SUMS` from the same
[GitHub release](https://github.com/IvanPopov200/constellarr-omdb-proxy/releases).
With `OMDB_API_KEY` exported on the host, run the following commands, replacing
`VERSION` with the release tag.

```sh
sha256sum -c SHA256SUMS
docker load -i constellarr-omdb-proxy-linux-amd64.tar.gz
docker run -d --name omdb-proxy --restart unless-stopped \
  -p 127.0.0.1:8080:8080 -v omdb-cache:/data -e OMDB_API_KEY \
  constellarr-omdb-proxy:VERSION
```

Pull requests and pushes to main build and test the image. Pushing a version tag
starting with `v` also publishes the tested image and its checksum.
