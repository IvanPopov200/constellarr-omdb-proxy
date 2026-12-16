from datetime import datetime, timezone
from pathlib import Path

import hosted_ai

ASSETS = {
    "/admin": ("index.html", "text/html"),
    "/admin/": ("index.html", "text/html"),
    "/admin/index.html": ("index.html", "text/html"),
    "/admin/dashboard.js": ("dashboard.js", "text/javascript"),
    "/admin/dashboard.css": ("dashboard.css", "text/css"),
}
SERVICES = ("tmdb", "omdb", "recommendations", "diagnosis")


def asset(path, start_response):
    filename, mime = ASSETS[path]
    body = (Path(__file__).parent / "admin" / filename).read_bytes()
    start_response("200 OK", [
        ("Content-Type", mime + "; charset=utf-8"), ("Cache-Control", "no-store"),
        ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer"),
        ("Content-Security-Policy", "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; object-src 'none'"),
    ])
    return [body]


def stats(db, now, days, search, providers):
    today = now // 86400
    first = today - days + 1
    daily = {day: {
        "date": datetime.fromtimestamp(day * 86400, timezone.utc).date().isoformat(),
        "active": 0, "new": 0, "requests": 0, "errors": 0, "ai": 0, "reports": 0,
    } for day in range(first, today + 1)}
    services = {name: {"name": name, "requests": 0, "errors": 0, "hits": 0, "latencyMs": 0, "tokens": 0}
                for name in SERVICES}
    for day, service, requests, errors, hits, ms, tokens in db.execute(
            "SELECT * FROM service_days WHERE day BETWEEN ? AND ?", (first, today)):
        daily[day]["requests"] += requests
        daily[day]["errors"] += errors
        if service in ("recommendations", "diagnosis"):
            daily[day]["ai"] += requests
        row = services[service]
        row["requests"] += requests
        row["errors"] += errors
        row["hits"] += hits
        row["latencyMs"] += ms
        row["tokens"] += tokens
    for row in services.values():
        row["latencyMs"] = round(row["latencyMs"] / max(1, row["requests"]))
    for day, active, reports in db.execute("""
        SELECT day, COUNT(*), SUM(reports) FROM activity WHERE day BETWEEN ? AND ? GROUP BY day
    """, (first, today)):
        daily[day].update(active=active, reports=reports)
    for day, count in db.execute("""
        SELECT created/86400, COUNT(*) FROM installations WHERE created/86400 BETWEEN ? AND ? GROUP BY 1
    """, (first, today)):
        daily[day]["new"] = count
    installations = dict(db.execute("""
        SELECT COUNT(*) AS total, COUNT(*) FILTER (WHERE seen/86400>=?) AS today,
        COUNT(*) FILTER (WHERE seen/86400>=?) AS week, COUNT(*) FILTER (WHERE seen/86400>=?) AS month,
        COUNT(*) FILTER (WHERE created/86400>=?) AS new, COUNT(*) FILTER (WHERE diagnostics) AS diagnostics,
        COUNT(*) FILTER (WHERE analytics) AS analytics, COUNT(*) FILTER (WHERE ai) AS ai FROM installations
    """, (today, today-6, today-29, first)).fetchone())
    downloads = dict(db.execute("""
        SELECT COALESCE(SUM(completed),0) AS completed, COALESCE(SUM(failed),0) AS failed FROM snapshots
    """).fetchone())
    versions = [dict(row) for row in db.execute("""
        SELECT version, COUNT(*) AS count FROM installations GROUP BY version ORDER BY count DESC, version LIMIT 100
    """)]
    platforms = [dict(row) for row in db.execute("""
        SELECT os || '/' || arch AS platform, COUNT(*) AS count FROM snapshots GROUP BY os,arch ORDER BY count DESC
    """)]
    issues = [dict(row) for row in db.execute("""
        SELECT e.code, e.version, SUM(e.count) AS count, COUNT(DISTINCT e.installation) AS affected,
               MAX(e.seen) AS lastSeen, a.advice
        FROM errors e LEFT JOIN advice a ON a.code=e.code WHERE e.day>=?
        GROUP BY e.code,e.version ORDER BY affected DESC, count DESC, lastSeen DESC LIMIT 100
    """, (first,))]
    recent = [dict(row) for row in db.execute("""
        SELECT id,version,created,seen AS lastSeen,diagnostics,analytics,ai FROM installations
        WHERE instr(id,?) ORDER BY seen DESC, id LIMIT 50
    """, (search,))]
    for row in recent:
        for key in ("ai", "diagnostics", "analytics"):
            row[key] = bool(row[key])
    limits = dict(db.execute("""
        SELECT daily AS aiDaily, per_install AS aiPerInstall,
          COALESCE((SELECT used FROM ai_usage WHERE day=?),0) AS aiUsed,
          COALESCE((SELECT used FROM quota WHERE day=?),0) AS omdbUsed FROM limits
    """, (today, today)).fetchone())
    limits.update(providers, aiEnabled=hosted_ai.available(), aiModel=hosted_ai.MODEL)
    return dict(days=days, now=now, installations=installations, daily=list(daily.values()),
                services=list(services.values()), versions=versions, platforms=platforms,
                downloads=downloads, issues=issues, recent=recent, limits=limits)
