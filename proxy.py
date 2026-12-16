import json
import os
import re
import sqlite3
import threading
import time
from concurrent.futures import Future
from contextlib import closing
from http import HTTPStatus
from http.client import HTTPException, HTTPSConnection
from urllib.parse import parse_qs, urlencode

import cloud

OMDB_KEY = os.environ.get("OMDB_API_KEY")
TMDB_KEY = os.environ.get("TMDB_API_KEY")
LIMIT = int(os.environ.get("OMDB_DAILY_BUDGET", "900"))
if not (OMDB_KEY or TMDB_KEY) or LIMIT < 1:
    raise ValueError("Configure OMDB_API_KEY or TMDB_API_KEY and a positive daily budget")

HOUR = 3600
ID = "[1-9][0-9]{0,9}"
TMDB_ROUTES = [
    (r"trending/(all|movie|tv|person)/(day|week)|movie/(popular|top_rated|upcoming|now_playing)"
     r"|tv/(popular|top_rated|on_the_air)|discover/(movie|tv)|watch/providers/(movie|tv|regions)", 3 * HOUR),
    (rf"(movie|tv)/{ID}|find/[A-Za-z0-9_.-]{{1,64}}", 48 * HOUR),
    (rf"collection/{ID}|person/{ID}(/combined_credits)?", 7 * 24 * HOUR),
    (r"search/(movie|tv|multi|person|collection)", 24 * HOUR),
]
APPENDS = {"videos", "credits", "images", "recommendations", "similar", "keywords",
           "release_dates", "content_ratings", "external_ids"}
TMDB_INTERVAL = 1 / 20  # TMDB allows about 50 requests per second per IP
STALE = 30 * 24 * HOUR  # expired answers are kept this long as a fallback during upstream failures

DB = cloud.DB
lock = threading.Lock()
inflight = {}
pace_lock = threading.Lock()
next_call = 0.0
with closing(sqlite3.connect(DB)) as db, db:
    db.executescript("""
        CREATE TABLE IF NOT EXISTS cache (query TEXT PRIMARY KEY, expires INTEGER, body BLOB);
        CREATE TABLE IF NOT EXISTS quota (day INTEGER PRIMARY KEY, used INTEGER NOT NULL);
    """)
    cloud.initialize(db)
    if "status" not in {row[1] for row in db.execute("PRAGMA table_info(cache)")}:
        db.execute("ALTER TABLE cache ADD COLUMN status TEXT NOT NULL DEFAULT '200 OK'")


def get(host, target):
    conn = HTTPSConnection(host, timeout=8)
    try:
        conn.request("GET", target)
        res = conn.getresponse()
        body = res.read(4 * 1024 * 1024 + 1)
        if len(body) > 4 * 1024 * 1024:
            raise ValueError("oversized response")
        return res.status, body
    finally:
        conn.close()


def failure(message):
    return json.dumps({"Response": "False", "Error": message}).encode()


def tmdb_failure(message):
    return json.dumps({"success": False, "status_message": message}).encode()


def once(key, load):
    with lock:
        future = inflight.get(key)
        owner = future is None
        if owner:
            future = inflight[key] = Future()
    if owner:
        try:
            future.set_result(load())
        except Exception as error:
            future.set_exception(error)
        finally:
            with lock:
                del inflight[key]
    return future.result()


def lookup(env, key, call, error):
    def load():
        with lock, closing(sqlite3.connect(DB)) as db:
            hit = db.execute("SELECT status, body, expires FROM cache WHERE query=?", (key,)).fetchone()
        now = int(time.time())
        if hit and hit[2] > now:
            return hit[0], hit[1], True
        try:
            status, body, ttl = call()
        except (OSError, ValueError, HTTPException):
            status, body, ttl = "502 Bad Gateway", error("Metadata service unavailable"), 0
        if ttl:
            with lock, closing(sqlite3.connect(DB)) as db, db:
                db.execute("DELETE FROM cache WHERE expires<?", (now - STALE,))
                db.execute("INSERT OR REPLACE INTO cache (query, expires, body, status) VALUES (?,?,?,?)",
                           (key, now + ttl, body, status))
        elif hit and hit[2] > now - STALE and status in ("429 Too Many Requests", "502 Bad Gateway"):
            return hit[0], hit[1], True
        return status, body, False
    status, body, env["cache_hit"] = once(key, load)
    return status, body


def omdb(query):
    day = int(time.time()) // 86400
    with lock, closing(sqlite3.connect(DB)) as db, db:
        db.execute("DELETE FROM quota WHERE day<?", (day,))
        db.execute("INSERT OR IGNORE INTO quota VALUES (?,0)", (day,))
        reserved = db.execute("UPDATE quota SET used=used+1 WHERE day=? AND used<?", (day, LIMIT)).rowcount
    if not reserved:
        return "429 Too Many Requests", failure("Request limit reached!"), 0
    status, body = get("www.omdbapi.com", "/?" + query + "&" + urlencode({"apikey": OMDB_KEY}))
    data = json.loads(body)
    if not isinstance(data, dict):
        raise ValueError("invalid upstream response")
    error = str(data.get("Error", "")).lower()
    if "limit" in error or status == 429:
        with lock, closing(sqlite3.connect(DB)) as db, db:
            db.execute("UPDATE quota SET used=? WHERE day=?", (LIMIT, day))
        return "429 Too Many Requests", failure("Request limit reached!"), 0
    if status != 200 or data.get("Response") not in ("True", "False"):
        return "502 Bad Gateway", failure("Metadata service unavailable"), 0
    body = json.dumps(data).encode()
    if data["Response"] == "True":
        return "200 OK", body, 7 * 24 * HOUR
    return "200 OK", body, HOUR if "not found" in error else 0


def pace():
    global next_call
    with pace_lock:
        now = time.monotonic()
        wait = next_call - now
        next_call = max(now, next_call) + TMDB_INTERVAL
    if wait > 0:
        time.sleep(wait)


def tmdb(path, query, ttl):
    pace()
    status, body = get("api.themoviedb.org", f"/3/{path}?{query}&{urlencode({'api_key': TMDB_KEY})}")
    json.loads(body)
    if status in (200, 400, 404, 422):
        return f"{status} {HTTPStatus(status).phrase}", body, {200: ttl, 404: HOUR}.get(status, 0)
    if status == 429:
        return "429 Too Many Requests", tmdb_failure("TMDB rate limit reached, try again shortly"), 0
    return "502 Bad Gateway", tmdb_failure(f"TMDB unavailable (HTTP {status})"), 0


def parse(raw):
    fields = parse_qs(raw, keep_blank_values=True)
    if len(raw) > 4096 or any(len(values) != 1 for values in fields.values()):
        return None
    return {key: values[0].strip() for key, values in fields.items()}


def handle_tmdb(env, path, raw):
    if not TMDB_KEY:
        return "503 Service Unavailable", tmdb_failure("TMDB is not configured on this server")
    path = path.rstrip("/")
    ttl = next((ttl for pattern, ttl in TMDB_ROUTES if re.fullmatch(pattern, path)), None)
    if not ttl:
        return "404 Not Found", tmdb_failure("Unknown endpoint")
    q = parse(raw)
    if q is not None:
        q.pop("api_key", None)
        appends = set(q.get("append_to_response", "").split(",")) - {""}
        if appends:
            q["append_to_response"] = ",".join(sorted(appends))
    if (q is None or not all(re.fullmatch(r"[a-z_]{1,40}(\.[gl]te)?", k) and len(v) <= 256 for k, v in q.items())
            or appends and (not appends <= APPENDS or not re.fullmatch(rf"(movie|tv)/{ID}", path))):
        return "400 Bad Request", tmdb_failure("Invalid query")
    query = urlencode(sorted(q.items()))
    return lookup(env, f"/3/{path}?{query}", lambda: tmdb(path, query, ttl), tmdb_failure)


def handle(env):
    if env["REQUEST_METHOD"] == "GET" and env["PATH_INFO"].startswith("/tmdb/3/"):
        return handle_tmdb(env, env["PATH_INFO"][8:], env.get("QUERY_STRING", ""))
    if env["REQUEST_METHOD"] != "GET" or env["PATH_INFO"] != "/":
        return "404 Not Found", failure("Unknown endpoint")
    if not OMDB_KEY:
        return "503 Service Unavailable", failure("OMDb is not configured on this server")
    q = parse(env.get("QUERY_STRING", ""))
    if q is None:
        return "400 Bad Request", failure("Invalid query")
    if "s" in q:
        valid = (q.keys() <= {"s", "type", "page"} and 0 < len(q["s"]) <= 256
                 and q.get("type") in ("movie", "series")
                 and re.fullmatch(r"[1-9][0-9]?|100", q.get("page", "1")))
    else:
        valid = (q.keys() <= {"i", "plot", "Season"} and re.fullmatch(r"tt[0-9]{7,12}", q.get("i", ""))
                 and q.get("plot", "full") == "full" and re.fullmatch(r"[0-9]{1,3}", q.get("Season", "1")))
    if not valid:
        return "400 Bad Request", failure("Invalid query")
    query = urlencode(sorted(q.items()))
    return lookup(env, query, lambda: omdb(query), failure)


def application(env, start_response):
    if env["PATH_INFO"].startswith(("/admin", "/v1/")):
        providers = {"omdbDaily": LIMIT, "omdbEnabled": bool(OMDB_KEY), "tmdbEnabled": bool(TMDB_KEY)}
        return cloud.application(env, start_response, handle, once, providers)
    try:
        if cloud.LEGACY:
            status, body = handle(env)
        else:
            status, body = "404 Not Found", failure("Unknown endpoint")
    except (OSError, ValueError, sqlite3.Error, HTTPException):
        status, body = "502 Bad Gateway", failure("Metadata service unavailable")
    start_response(status, [("Content-Type", "application/json"), ("Cache-Control", "no-store")])
    return [body]
