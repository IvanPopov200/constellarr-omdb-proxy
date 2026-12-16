import hashlib
import hmac
import json
import os
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from http import HTTPStatus
from http.client import HTTPException
from urllib.parse import parse_qs

import dashboard
import hosted_ai

DB = os.getenv("CACHE_DB", "/data/cache.sqlite")
ADMIN = os.getenv("CLOUD_ADMIN_TOKEN", "")
if ADMIN and not re.fullmatch(r"[!-~]{32,256}", ADMIN):
    raise ValueError("CLOUD_ADMIN_TOKEN must be 32-256 printable ASCII characters without spaces")
SIGNUPS = int(os.getenv("CLOUD_SIGNUPS_DAILY", "10000"))
METADATA = int(os.getenv("CLOUD_METADATA_DAILY", "20000"))
LEGACY = os.getenv("CLOUD_LEGACY_METADATA", "1") != "0"
OS = {"aix", "android", "darwin", "dragonfly", "freebsd", "illumos", "ios", "js", "linux",
      "netbsd", "openbsd", "plan9", "solaris", "wasip1", "windows"}
ARCH = {"386", "amd64", "arm", "arm64", "loong64", "mips", "mipsle", "mips64", "mips64le",
        "ppc64", "ppc64le", "riscv64", "s390x", "wasm"}


def initialize(db):
    db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS installations (
            id TEXT PRIMARY KEY DEFAULT (lower(hex(randomblob(8)))), digest TEXT UNIQUE NOT NULL,
            version TEXT, policy INTEGER, diagnostics INTEGER, analytics INTEGER, ai INTEGER,
            created INTEGER, consented INTEGER, seen INTEGER
        );
        CREATE TABLE IF NOT EXISTS revoked (digest TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS signups (day INTEGER PRIMARY KEY, used INTEGER);
        CREATE TABLE IF NOT EXISTS activity (
            installation TEXT REFERENCES installations(id) ON DELETE CASCADE, day INTEGER,
            metadata INTEGER DEFAULT 0, ai INTEGER DEFAULT 0, reports INTEGER DEFAULT 0,
            PRIMARY KEY(installation, day)
        );
        CREATE TABLE IF NOT EXISTS reports (
            installation TEXT REFERENCES installations(id) ON DELETE CASCADE, day INTEGER, id TEXT,
            PRIMARY KEY(installation, id)
        );
        CREATE TABLE IF NOT EXISTS errors (
            installation TEXT REFERENCES installations(id) ON DELETE CASCADE, day INTEGER,
            code TEXT, version TEXT, count INTEGER, seen INTEGER,
            PRIMARY KEY(installation, day, code, version)
        );
        CREATE TABLE IF NOT EXISTS snapshots (
            installation TEXT PRIMARY KEY REFERENCES installations(id) ON DELETE CASCADE, day INTEGER,
            os TEXT, arch TEXT, completed INTEGER, failed INTEGER
        );
        CREATE TABLE IF NOT EXISTS service_days (
            day INTEGER, service TEXT, requests INTEGER, errors INTEGER, hits INTEGER, ms INTEGER, tokens INTEGER,
            PRIMARY KEY(day,service)
        );
        CREATE TABLE IF NOT EXISTS advice (code TEXT PRIMARY KEY, day INTEGER, advice TEXT);
        CREATE TABLE IF NOT EXISTS ai_usage (day INTEGER PRIMARY KEY, used INTEGER);
        CREATE TABLE IF NOT EXISTS limits (id INTEGER PRIMARY KEY, daily INTEGER, per_install INTEGER);
    """)
    daily = os.getenv("CLOUD_AI_DAILY", "1000").strip().lower()
    db.execute("INSERT OR IGNORE INTO limits VALUES(1,?,?)",
               (None if daily == "unlimited" else int(daily), int(os.getenv("CLOUD_AI_PER_INSTALL", "20"))))


@contextmanager
def transaction(write=True):
    with closing(sqlite3.connect(DB)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield db


last_pruned = None


def prune(day):
    global last_pruned
    if last_pruned != day:
        with transaction() as db:
            for table in ("service_days", "reports", "errors", "snapshots", "activity"):
                db.execute(f"DELETE FROM {table} WHERE day<?", (day - 29,))
            db.execute("DELETE FROM advice WHERE day<?", (day - 6,))
            db.execute("DELETE FROM ai_usage WHERE day<?", (day,))
            db.execute("DELETE FROM signups WHERE day<?", (day,))
            db.execute("DELETE FROM cache WHERE expires<?", (day * 86400 - 30 * 86400,))
        last_pruned = day


class RequestError(Exception):
    pass


def require(condition, status=400):
    if not condition:
        raise RequestError(status)


def read_json(env):
    require(env.get("CONTENT_TYPE", "").split(";")[0].strip().lower() == "application/json", 415)
    length = env.get("CONTENT_LENGTH", "")
    require(re.fullmatch(r"[0-9]{1,6}", length) and 0 < int(length) <= 8192, 413)
    try:
        data = json.loads(env["wsgi.input"].read(int(length)).decode("utf-8"))
    except (ValueError, RecursionError):
        raise RequestError(400) from None
    require(isinstance(data, dict))
    return data


def matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value)


def number(n, high=2147483647):
    return type(n) is int and 0 <= n <= high


def version(data):
    require(matches(r"[a-zA-Z0-9._+-]{1,64}", data.get("version")))
    return data["version"]


def revoke(db, installation):
    db.execute("INSERT INTO revoked SELECT digest FROM installations WHERE id=?", (installation,))
    db.execute("DELETE FROM installations WHERE id=?", (installation,))


def enroll(db, client, digest, data, now):
    require(data.keys() == {"version", "policy", "diagnostics", "analytics", "ai"})
    require(type(data["policy"]) is int and data["policy"] == 1)
    require(all(type(data[key]) is bool for key in ("analytics", "diagnostics", "ai")))
    version(data)
    if not client:
        day = now // 86400
        db.execute("INSERT OR IGNORE INTO signups VALUES (?,0)", (day,))
        require(db.execute("UPDATE signups SET used=used+1 WHERE day=? AND used<?", (day, SIGNUPS)).rowcount, 429)
    db.execute("""
        INSERT INTO installations(digest,version,policy,diagnostics,analytics,ai,created,consented,seen)
        VALUES (:digest,:version,:policy,:diagnostics,:analytics,:ai,:now,:now,:now)
        ON CONFLICT(digest) DO UPDATE SET version=:version, policy=:policy, seen=:now,
          diagnostics=:diagnostics, analytics=:analytics, ai=:ai,
          consented=CASE WHEN (policy,diagnostics,analytics,ai) != (:policy,:diagnostics,:analytics,:ai)
                    THEN :now ELSE consented END
    """, dict(data, digest=digest, now=now))
    if client and not data["analytics"]:
        db.execute("DELETE FROM snapshots WHERE installation=?", (client["id"],))
    if client and not data["diagnostics"]:
        db.execute("DELETE FROM errors WHERE installation=?", (client["id"],))
    return db.execute("SELECT * FROM installations WHERE digest=?", (digest,)).fetchone()


def report(db, client, data, now):
    day = now // 86400
    uid = client["id"]
    require(data.keys() <= {"id", "errors", "platform", "version"} and ("errors" in data or "platform" in data))
    require(matches("[a-f0-9]{32}", data.get("id")))
    release = version(data)
    if "platform" in data:
        require(client["analytics"], 403)
        p = data["platform"]
        require(isinstance(p, dict) and p.keys() == {"os", "arch", "completed", "failed"}
                and isinstance(p["os"], str) and p["os"] in OS and isinstance(p["arch"], str) and p["arch"] in ARCH
                and number(p["completed"]) and number(p["failed"]))
    if "errors" in data:
        require(client["diagnostics"], 403)
        errors = data["errors"]
        require(isinstance(errors, list) and 1 <= len(errors) <= len(hosted_ai.CODES))
        codes = set()
        for error in errors:
            require(isinstance(error, dict) and error.keys() == {"code", "count"}
                    and isinstance(error["code"], str) and error["code"] in hosted_ai.CODES
                    and error["code"] not in codes and number(error["count"]) and error["count"])
            codes.add(error["code"])
    if not db.execute("INSERT OR IGNORE INTO reports VALUES (?,?,?)", (uid, day, data["id"])).rowcount:
        return
    require(db.execute("""
        UPDATE activity SET reports=reports+1 WHERE installation=? AND day=? AND reports<1440
    """, (uid, day)).rowcount, 429)
    db.execute("UPDATE installations SET version=? WHERE id=?", (release, uid))
    if "platform" in data:
        db.execute("INSERT OR REPLACE INTO snapshots VALUES (?,?,?,?,?,?)",
                   (uid, day, p["os"], p["arch"], p["completed"], p["failed"]))
    for error in data.get("errors", []):
        db.execute("""
            INSERT INTO errors VALUES (?,?,?,?,?,?)
            ON CONFLICT DO UPDATE SET count=count+excluded.count, seen=excluded.seen
        """, (uid, day, error["code"], release, error["count"], now))


def admin(env, method, path, authorized, now, providers):
    require(ADMIN, 503)
    require(authorized, 401)
    if path == "stats" and method == "GET":
        query = parse_qs(env.get("QUERY_STRING", ""))
        days = query.get("days", ["7"])[0]
        search = query.get("search", [""])[0].strip().lower()
        require(days in ("1", "7", "30") and matches("[0-9a-f]{0,16}", search))
        with transaction(False) as db:
            return dashboard.stats(db, now, int(days), search, providers)
    require(method == "POST" and path in ("limits", "revoke"), 404)
    data = read_json(env)
    with transaction() as db:
        if path == "limits":
            require(data.keys() == {"aiDaily", "aiPerInstall"} and number(data["aiPerInstall"], 1000000)
                    and (data["aiDaily"] is None or number(data["aiDaily"], 1000000)))
            db.execute("UPDATE limits SET daily=?, per_install=?", (data["aiDaily"], data["aiPerInstall"]))
        else:
            require(data.keys() == {"id"} and matches("[a-f0-9]{16}", data["id"]))
            revoke(db, data["id"])
    return {"ok": True}


def generate(service, uid, day, data, once):
    tokens = 0

    def load():
        nonlocal tokens
        with transaction() as db:
            if service == "diagnosis":
                cached = db.execute("SELECT advice FROM advice WHERE code=?", (data["code"],)).fetchone()
                if cached:
                    return dict(cached), True
            db.execute("INSERT OR IGNORE INTO ai_usage VALUES (?,0)", (day,))
            require(db.execute("""
                UPDATE ai_usage SET used=used+1 WHERE day=?
                  AND EXISTS (SELECT 1 FROM limits WHERE daily IS NULL OR ai_usage.used < daily)
            """, (day,)).rowcount, 429)
            require(db.execute("""
                UPDATE activity SET ai=ai+1 WHERE installation=? AND day=? AND ai<(SELECT per_install FROM limits)
            """, (uid, day)).rowcount, 429)
        payload, tokens = hosted_ai.generate(service, data)
        if service == "diagnosis":
            with transaction() as db:
                db.execute("INSERT OR REPLACE INTO advice VALUES (?,?,?)", (data["code"], day, payload["advice"]))
        return payload, False

    # Only the caller performing a shared lookup accounts for upstream tokens.
    payload, cached = once("advice/" + data["code"], load) if service == "diagnosis" else load()
    return payload, tokens, cached


def route(env, metadata, once, providers):
    method = env["REQUEST_METHOD"]
    path = env["PATH_INFO"].removeprefix("/v1/")
    now = int(time.time())
    day = now // 86400
    prune(day)
    auth = env.get("HTTP_AUTHORIZATION", "")
    is_admin = hmac.compare_digest(auth.encode(), ("Bearer " + ADMIN).encode())
    if path.startswith("admin/"):
        return admin(env, method, path[6:], is_admin, now, providers)
    require(not is_admin and matches("Bearer [0-9a-f]{64}", auth), 401)
    digest = hashlib.sha256(auth[7:].encode()).hexdigest()
    data = read_json(env) if method in ("PUT", "POST") else {}
    with transaction() as db:
        client = db.execute("SELECT * FROM installations WHERE digest=?", (digest,)).fetchone()
        if path == "installation" and method == "DELETE":
            if client:
                revoke(db, client["id"])
            return {"ok": True}
        if path == "installation" and method == "PUT":
            require(not db.execute("SELECT 1 FROM revoked WHERE digest=?", (digest,)).fetchone(), 401)
            client = enroll(db, client, digest, data, now)
        require(client, 401)
        uid = client["id"]
        db.execute("INSERT OR IGNORE INTO activity(installation,day) VALUES(?,?)", (uid, day))
        db.execute("UPDATE installations SET seen=? WHERE id=?", (now, uid))
        if path == "installation" and method == "PUT":
            return {"aiAvailable": hosted_ai.available()}
        if path == "report" and method == "POST":
            report(db, client, data, now)
            return {"ok": True}
        if method == "GET" and (path in ("metadata", "metadata/") or path.startswith("metadata/tmdb/3/")):
            service = "tmdb" if path.startswith("metadata/tmdb/") else "omdb"
            require(db.execute("""
                UPDATE activity SET metadata=metadata+1 WHERE installation=? AND day=? AND metadata<?
            """, (uid, day, METADATA)).rowcount, 429)
        else:
            require(method == "POST" and path in ("recommendations", "diagnosis"), 404)
            service = path
            require(client["ai"] and (path != "diagnosis" or client["diagnostics"]), 403)
            require(hosted_ai.valid_input(service, data))
            require(hosted_ai.available(), 503)
    start = time.monotonic()
    hits = errors = tokens = 0
    try:
        if service in ("tmdb", "omdb"):
            request = {"REQUEST_METHOD": "GET", "PATH_INFO": path[8:] or "/", "QUERY_STRING": env.get("QUERY_STRING", "")}
            status, body = metadata(request)
            hits = int(request.get("cache_hit", False))
            errors = int(status[0] in "45")
            return status, body
        payload, tokens, hits = generate(service, uid, day, data, once)
        return payload
    except (OSError, ValueError, HTTPException, RequestError, sqlite3.Error):
        errors = 1
        raise
    finally:
        ms = round(1000 * (time.monotonic() - start))
        with transaction() as db:
            db.execute("""
                INSERT INTO service_days VALUES(?,?,1,?,?,?,?)
                ON CONFLICT DO UPDATE SET requests=requests+1, errors=errors+excluded.errors,
                  hits=hits+excluded.hits, ms=ms+excluded.ms, tokens=tokens+excluded.tokens
            """, (day, service, errors, hits, ms, tokens))


def application(env, start_response, metadata, once, providers):
    if env["REQUEST_METHOD"] == "GET" and env["PATH_INFO"] in dashboard.ASSETS:
        return dashboard.asset(env["PATH_INFO"], start_response)
    status = 200
    try:
        payload = route(env, metadata, once, providers)
    except RequestError as error:
        status = error.args[0]
        payload = {"error": HTTPStatus(status).phrase}
    except (OSError, ValueError, sqlite3.Error, HTTPException, RecursionError):
        status, payload = 502, {"error": "Service unavailable"}
    if isinstance(payload, tuple):
        line, body = payload
    else:
        line, body = f"{status} {HTTPStatus(status).phrase}", json.dumps(payload).encode()
    start_response(line, [("Content-Type", "application/json"), ("Cache-Control", "no-store"),
                          ("X-Content-Type-Options", "nosniff")])
    return [body]
