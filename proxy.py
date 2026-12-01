import json
import os
import re
import sqlite3
import threading
import time
from contextlib import closing
from http.client import HTTPException, HTTPSConnection
from urllib.parse import parse_qs, urlencode

KEY = os.environ["OMDB_API_KEY"]
LIMIT = int(os.environ.get("OMDB_DAILY_BUDGET", "900"))
if not KEY or LIMIT < 1:
    raise ValueError("Configure an upstream key and a positive daily budget")

DB = os.environ.get("CACHE_DB", "/data/cache.sqlite")
lock = threading.Lock()
with closing(sqlite3.connect(DB)) as db:
    db.executescript("""
        CREATE TABLE IF NOT EXISTS cache (query TEXT PRIMARY KEY, expires INTEGER, body BLOB);
        CREATE TABLE IF NOT EXISTS quota (day INTEGER PRIMARY KEY, used INTEGER NOT NULL);
    """)


def upstream(query):
    conn = HTTPSConnection("www.omdbapi.com", timeout=8)
    try:
        conn.request("GET", "/?" + query + "&" + urlencode({"apikey": KEY}))
        res = conn.getresponse()
        body = res.read(4 * 1024 * 1024 + 1)
        if len(body) > 4 * 1024 * 1024:
            raise ValueError("oversized response")
        return res.status, json.loads(body)
    finally:
        conn.close()


def failure(message):
    return json.dumps({"Response": "False", "Error": message}).encode()


def lookup(query):
    with lock, closing(sqlite3.connect(DB)) as db:
        now = int(time.time())
        day = now // 86400
        hit = db.execute("SELECT body FROM cache WHERE query=? AND expires>?", (query, now)).fetchone()
        if hit:
            return "200 OK", hit[0]
        with db:
            db.execute("DELETE FROM quota WHERE day<?", (day,))
            db.execute("INSERT OR IGNORE INTO quota VALUES (?,0)", (day,))
            reserved = db.execute("UPDATE quota SET used=used+1 WHERE day=? AND used<?", (day, LIMIT))
        if not reserved.rowcount:
            return "429 Too Many Requests", failure("Request limit reached!")
        status, data = upstream(query)
        if not isinstance(data, dict):
            raise ValueError("invalid upstream response")
        error = str(data.get("Error", "")).lower()
        if "limit" in error or status == 429:
            with db:
                db.execute("UPDATE quota SET used=? WHERE day=?", (LIMIT, day))
            return "429 Too Many Requests", failure("Request limit reached!")
        if status != 200 or data.get("Response") not in ("True", "False"):
            return "502 Bad Gateway", failure("Metadata service unavailable")
        body = json.dumps(data).encode()
        if data["Response"] == "True" or "not found" in error:
            ttl = 7 * 86400 if data["Response"] == "True" else 3600
            with db:
                db.execute("DELETE FROM cache WHERE expires<=?", (now,))
                db.execute("INSERT OR REPLACE INTO cache VALUES (?,?,?)", (query, now + ttl, body))
        return "200 OK", body


def handle(env):
    if env["REQUEST_METHOD"] != "GET" or env["PATH_INFO"] != "/":
        return "404 Not Found", failure("Unknown endpoint")
    raw = env.get("QUERY_STRING", "")
    if len(raw) > 4096:
        return "400 Bad Request", failure("Invalid query")
    fields = parse_qs(raw, keep_blank_values=True)
    if any(len(values) != 1 for values in fields.values()):
        return "400 Bad Request", failure("Invalid query")
    q = {key: values[0].strip() for key, values in fields.items()}
    if "s" in q:
        valid = (q.keys() <= {"s", "type", "page"} and 0 < len(q["s"]) <= 256
                 and q.get("type") in ("movie", "series")
                 and re.fullmatch(r"[1-9][0-9]?|100", q.get("page", "1")))
    else:
        valid = (q.keys() <= {"i", "plot", "Season"} and re.fullmatch(r"tt[0-9]{7,12}", q.get("i", ""))
                 and q.get("plot", "full") == "full" and re.fullmatch(r"[0-9]{1,3}", q.get("Season", "1")))
    if not valid:
        return "400 Bad Request", failure("Invalid query")
    return lookup(urlencode(sorted(q.items())))


def application(env, start_response):
    try:
        status, body = handle(env)
    except (OSError, ValueError, sqlite3.Error, HTTPException):
        status, body = "502 Bad Gateway", failure("Metadata service unavailable")
    start_response(status, [("Content-Type", "application/json"), ("Cache-Control", "no-store")])
    return [body]
