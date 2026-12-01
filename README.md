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
