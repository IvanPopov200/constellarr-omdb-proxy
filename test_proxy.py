import io
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import patch
from urllib.parse import urlsplit

directory = tempfile.TemporaryDirectory()
os.environ.update(CACHE_DB=directory.name + "/cache", OMDB_API_KEY="omdb-test", TMDB_API_KEY="tmdb-test")
import proxy  # noqa: E402

pace = proxy.pace

MOVIE = {"id": 603, "title": "The Matrix", "credits": {"cast": [{"id": 6384, "name": "Keanu Reeves"}]}}
TRENDING = {"page": 1, "results": [{"id": 603, "media_type": "movie", "title": "The Matrix"}]}
NOT_FOUND = {"success": False, "status_code": 34, "status_message": "The resource you requested could not be found."}


def reply(status, data):
    return status, json.dumps(data).encode()


def request(path, query=""):
    status, body = proxy.handle({"REQUEST_METHOD": "GET", "PATH_INFO": path, "QUERY_STRING": query})
    return status, json.loads(body)


class ProxyTest(unittest.TestCase):
    def setUp(self):
        with closing(sqlite3.connect(proxy.DB)) as db, db:
            db.execute("DELETE FROM cache")
            db.execute("DELETE FROM quota")
        patcher = patch.object(proxy, "pace")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_omdb_duplicates_and_quota(self):
        found = reply(200, {"Response": "True"})
        with patch.object(proxy, "LIMIT", 1), patch.object(proxy, "get", return_value=found) as get:
            with ThreadPoolExecutor(4) as pool:
                statuses = list(pool.map(lambda title: request("/", "i=" + title)[0], ["tt0133093"] * 4))
            self.assertEqual(statuses, ["200 OK"] * 4)
            self.assertEqual(request("/", "i=tt0133094")[0], "429 Too Many Requests")
            self.assertEqual(request("/", "i=tt0133093")[0], "200 OK")
            get.assert_called_once_with("www.omdbapi.com", "/?i=tt0133093&apikey=omdb-test")

    def test_tmdb_allow_list(self):
        with patch.object(proxy, "get", return_value=reply(200, MOVIE)) as get:
            for path, query in [
                ("trending/all/week", ""), ("movie/now_playing", "region=US"), ("tv/on_the_air", ""),
                ("discover/movie", "with_watch_providers=8&watch_region=US&primary_release_date.gte=2020-01-01"),
                ("watch/providers/tv", ""), ("movie/603", "append_to_response=videos,credits,images"),
                ("tv/1399/", "append_to_response=content_ratings,external_ids"), ("collection/2344", ""),
                ("person/6384/combined_credits", ""), ("find/tt0133093", "external_source=imdb_id"),
                ("search/multi", "query=matrix"),
            ]:
                self.assertEqual(request("/tmdb/3/" + path, query), ("200 OK", MOVIE), path)
            for path in ["movie/603/videos", "account/1", "movie/latest", "tv/1399/season/1", "authentication"]:
                self.assertEqual(request("/tmdb/3/" + path)[0], "404 Not Found", path)
            for path, query in [("movie/603", "append_to_response=watch/providers"),
                                ("collection/2344", "append_to_response=images"), ("search/movie", "query=a&query=b")]:
                self.assertEqual(request("/tmdb/3/" + path, query)[0], "400 Bad Request", path)
            self.assertEqual(get.call_count, 11)

    def test_tmdb_cache_keys_and_lifetimes(self):
        with patch("time.time", return_value=1700000000), \
                patch.object(proxy, "get", return_value=reply(200, MOVIE)) as get:
            request("/tmdb/3/movie/603", "language=en-US&append_to_response=videos,credits&api_key=client")
            request("/tmdb/3/movie/603/", "append_to_response=credits,videos&language=en-US")
            get.assert_called_once_with("api.themoviedb.org", "/3/movie/603?append_to_response=credits%2Cvideos"
                                        "&language=en-US&api_key=tmdb-test")
            for path in ["trending/movie/day", "collection/2344", "search/movie?query=matrix"]:
                path, _, query = path.partition("?")
                request("/tmdb/3/" + path, query)
        with closing(sqlite3.connect(proxy.DB)) as db, db:
            lifetimes = dict(db.execute("SELECT query, expires - (SELECT MIN(expires) FROM cache) FROM cache"))
        self.assertEqual(lifetimes, {
            "/3/trending/movie/day?": 0, "/3/search/movie?query=matrix": 21 * 3600,
            "/3/movie/603?append_to_response=credits%2Cvideos&language=en-US": 45 * 3600,
            "/3/collection/2344?": 165 * 3600,
        })

    def test_tmdb_not_found_is_cached_for_an_hour(self):
        with patch.object(proxy, "get", return_value=reply(404, NOT_FOUND)) as get:
            self.assertEqual(request("/tmdb/3/movie/999999999"), ("404 Not Found", NOT_FOUND))
            self.assertEqual(request("/tmdb/3/movie/999999999")[0], "404 Not Found")
            with patch("time.time", return_value=proxy.time.time() + 3601):
                request("/tmdb/3/movie/999999999")
            self.assertEqual(get.call_count, 2)

    def test_tmdb_serves_expired_answers_during_limits_and_outages(self):
        with patch.object(proxy, "get", return_value=reply(200, TRENDING)):
            request("/tmdb/3/trending/all/day")
        later = proxy.time.time() + 4 * 3600
        with patch("time.time", return_value=later):
            for failure in [reply(429, {}), reply(503, {}), OSError("timeout")]:
                with patch.object(proxy, "get", side_effect=[failure]):
                    self.assertEqual(request("/tmdb/3/trending/all/day"), ("200 OK", TRENDING))
            with patch.object(proxy, "get", return_value=reply(429, {})):
                self.assertEqual(request("/tmdb/3/trending/all/week"), ("429 Too Many Requests", {
                    "success": False, "status_message": "TMDB rate limit reached, try again shortly"}))
            with patch.object(proxy, "get", side_effect=OSError("timeout")):
                self.assertEqual(request("/tmdb/3/trending/all/week")[0], "502 Bad Gateway")

        with patch("time.time", return_value=later + proxy.STALE), patch.object(proxy, "get", side_effect=OSError()):
            self.assertEqual(request("/tmdb/3/trending/all/day")[0], "502 Bad Gateway")

    def test_slow_upstream_does_not_block_other_requests(self):
        release = threading.Event()

        def get(host, target):
            if "movie/603" in target:
                release.wait(5)
            return reply(200, MOVIE if "tmdb" in host else {"Response": "True"})

        with patch.object(proxy, "get", side_effect=get) as upstream, ThreadPoolExecutor(4) as pool:
            slow = [pool.submit(request, "/tmdb/3/movie/603") for _ in range(3)]
            self.assertEqual(request("/tmdb/3/movie/550")[0], "200 OK")
            self.assertEqual(request("/", "i=tt0133093")[0], "200 OK")
            release.set()
            self.assertEqual([future.result()[0] for future in slow], ["200 OK"] * 3)
            self.assertEqual(upstream.call_count, 3)

    def test_unconfigured_provider(self):
        with patch.object(proxy, "TMDB_KEY", None):
            self.assertEqual(request("/tmdb/3/movie/603"), ("503 Service Unavailable", {
                "success": False, "status_message": "TMDB is not configured on this server"}))
        with patch.object(proxy, "OMDB_KEY", None):
            self.assertEqual(request("/", "i=tt0133093")[0], "503 Service Unavailable")

    def test_rate_limiter_spaces_upstream_calls(self):
        with patch.object(proxy, "next_call", 0.0), patch("time.monotonic", return_value=0.0), \
                patch("time.sleep") as sleep:
            for _ in range(3):
                pace()
        waits = [call.args[0] for call in sleep.call_args_list]
        self.assertEqual(waits, [proxy.TMDB_INTERVAL, 2 * proxy.TMDB_INTERVAL])


TOKEN = "a" * 64
ADMIN = "admin-" + "0" * 40
PREFERENCES = {"policy": 1, "version": "v1.0.0-rc.1+test", "analytics": True, "diagnostics": True, "ai": True}
REPORT = {"id": "c" * 32, "version": "dev", "errors": [{"code": "timeout", "count": 2}],
          "platform": {"os": "linux", "arch": "amd64", "completed": 42, "failed": 7}}


def api(method, path, data=None, token=TOKEN):
    body = json.dumps(data).encode() if data is not None else b""
    name, _, query = path.partition("?")
    env = {"REQUEST_METHOD": method, "PATH_INFO": "/v1/" + name, "QUERY_STRING": query,
           "CONTENT_TYPE": "application/json", "CONTENT_LENGTH": str(len(body)), "wsgi.input": io.BytesIO(body),
           "HTTP_AUTHORIZATION": "Bearer " + token}
    status = []
    raw = b"".join(proxy.application(env, lambda line, _: status.append(int(line.split()[0]))))
    return status[0], json.loads(raw)


class CloudTest(unittest.TestCase):
    def setUp(self):
        for obj, key, value in [(proxy.cloud, "ADMIN", ADMIN), (proxy.cloud.hosted_ai, "MODEL", "test")]:
            context = patch.object(obj, key, value)
            context.start()
            self.addCleanup(context.stop)
        with proxy.cloud.transaction() as db:
            for table in ("cache", "quota", "installations", "revoked", "signups", "service_days", "ai_usage", "advice"):
                db.execute("DELETE FROM " + table)
            db.execute("UPDATE limits SET daily=100,per_install=10")

    def stats(self, query=""):
        status, dashboard = api("GET", "admin/stats" + query, token=ADMIN)
        self.assertEqual(status, 200)
        return dashboard

    def enroll(self, token=TOKEN, **overrides):
        status, data = api("PUT", "installation", dict(PREFERENCES, **overrides), token)
        self.assertEqual(status, 200)
        self.assertIsInstance(data["aiAvailable"], bool)

    def test_enrollment_admin_and_revocation(self):
        self.assertEqual(api("GET", "admin/stats")[0], 401)
        self.assertEqual(api("PUT", "installation", PREFERENCES, "invalid")[0], 401)
        self.assertEqual(api("PUT", "installation", dict(PREFERENCES, policy=True))[0], 400)
        self.assertEqual(api("PUT", "installation", dict(PREFERENCES, analytics="yes"))[0], 400)
        with patch.object(proxy.cloud, "SIGNUPS", 1):
            self.enroll()
            self.enroll()
            self.assertEqual(api("PUT", "installation", PREFERENCES, "b" * 64)[0], 429)
        self.assertEqual(api("POST", "report", REPORT)[0], 200)
        stats = self.stats("?days=30")
        self.assertEqual(len(stats["daily"]), 30)
        self.assertNotIn(TOKEN, json.dumps(stats))
        self.assertEqual(stats["installations"]["total"], 1)
        self.assertEqual(stats["daily"][-1]["active"], 1)
        uid = stats["recent"][0]["id"]
        self.assertEqual(len(self.stats("?search=" + uid)["recent"]), 1)
        self.assertEqual(api("POST", "admin/revoke", {"id": uid})[0], 401)
        self.assertEqual(api("POST", "admin/revoke", {"id": uid}, ADMIN)[0], 200)
        self.assertEqual(api("PUT", "installation", PREFERENCES)[0], 401)
        self.assertEqual(api("GET", "metadata/?i=tt0133093")[0], 401)
        stats = self.stats()
        self.assertEqual(stats["installations"]["total"], 0)
        self.assertFalse(stats["issues"] or stats["platforms"] or stats["recent"])
        self.enroll("b" * 64)
        for _ in range(2):
            self.assertEqual(api("DELETE", "installation", token="b" * 64)[0], 200)
        self.assertEqual(api("POST", "report", REPORT, "b" * 64)[0], 401)

    def test_report_scopes_retries_and_retention(self):
        self.enroll(analytics=False)
        self.assertEqual(api("POST", "report", REPORT)[0], 403)
        self.enroll(diagnostics=False)
        self.assertEqual(api("POST", "report", REPORT)[0], 403)
        self.enroll()
        for bad in [{"name": "private"}, {"id": "wrong"}, {"version": "a/b"},
                    {"platform": dict(REPORT["platform"], os="private")},
                    {"errors": [{"code": "timeout", "count": True}]},
                    {"errors": [{"code": "timeout", "count": 1, "message": "secret"}]},
                    {"errors": [{"code": "unknown", "count": 1}]}]:
            self.assertEqual(api("POST", "report", dict(REPORT, **bad))[0], 400, bad)
        with ThreadPoolExecutor(4) as pool:
            self.assertEqual(list(pool.map(lambda _: api("POST", "report", REPORT)[0], range(4))), [200] * 4)
        self.assertEqual(self.stats()["daily"][-1]["reports"], 1)
        self.assertEqual(api("POST", "report", dict(REPORT, id="f" * 32))[0], 200)
        stats = self.stats()
        self.assertEqual((stats["issues"][0]["count"], stats["issues"][0]["affected"]), (4, 1))
        self.assertEqual(stats["downloads"], {"completed": 42, "failed": 7})
        self.assertEqual(stats["platforms"], [{"platform": "linux/amd64", "count": 1}])
        self.enroll(diagnostics=False, analytics=False)
        self.assertFalse(self.stats()["platforms"] or self.stats()["issues"])
        self.enroll()
        self.assertEqual(api("POST", "report", dict(REPORT, id="e" * 32))[0], 200)
        with patch("time.time", return_value=proxy.time.time() + 30 * 86400):
            stats = self.stats()
            self.assertFalse(stats["platforms"] or stats["issues"] or stats["installations"]["month"])
            self.assertEqual(stats["installations"]["total"], 1)

    def test_authenticated_metadata_budget_cache_and_stats(self):
        with patch.object(proxy, "get", return_value=reply(200, MOVIE)) as get, \
                patch.object(proxy.cloud, "METADATA", 2), patch.object(proxy.cloud, "LEGACY", False):
            path = "metadata/tmdb/3/movie/603"
            self.assertEqual(api("GET", path)[0], 401)
            self.enroll()
            self.assertEqual(api("GET", path), (200, MOVIE))
            self.assertEqual(api("GET", path), (200, MOVIE))
            get.assert_called_once_with("api.themoviedb.org", "/3/movie/603?&api_key=tmdb-test")
            tmdb = next(row for row in self.stats()["services"] if row["name"] == "tmdb")
            self.assertEqual((tmdb["requests"], tmdb["hits"]), (2, 1))
            self.assertEqual(api("GET", "metadata?i=tt0133093")[0], 429)
        with patch.object(proxy, "get", return_value=reply(200, {"Response": "True"})):
            self.assertEqual(api("GET", "metadata/?i=tt0133093"), (200, {"Response": "True"}))
            self.assertEqual(self.stats()["limits"]["omdbUsed"], 1)

    def test_task_specific_ai_scopes_limits_and_cache(self):
        rec = {"genres": ["Drama"], "mediaType": "tv", "count": 3}
        candidate = {"title": "Synthetic", "mediaType": "tv", "year": 2001}
        self.enroll(ai=False)
        self.assertEqual(api("POST", "recommendations", rec)[0], 403)
        self.enroll(diagnostics=False)
        self.assertEqual(api("POST", "diagnosis", {"code": "timeout"})[0], 403)
        self.assertEqual(api("POST", "recommendations", dict(rec, prompt="private"))[0], 400)
        self.assertEqual(api("POST", "recommendations", dict(rec, count=11))[0], 400)
        self.enroll()
        self.enroll("b" * 64)
        self.assertEqual(api("POST", "admin/limits", {"aiDaily": 2, "aiPerInstall": 1}, ADMIN)[0], 200)
        with patch.object(proxy.cloud.hosted_ai, "URL", urlsplit("https://example.org/v1")), \
                patch.object(proxy.cloud.hosted_ai, "HTTPSConnection") as conn:
            res = conn.return_value.getresponse.return_value
            res.status = 200
            for path, data, reply_body, token in [
                ("recommendations", rec, {"candidates": [candidate]}, TOKEN),
                ("diagnosis", {"code": "timeout"}, {"advice": "Check connectivity."}, "b" * 64),
            ]:
                res.read.return_value = json.dumps({"choices": [{"message": {"content": json.dumps(reply_body)}}],
                                                    "usage": {"total_tokens": 30}}).encode()
                self.assertEqual(api("POST", path, data, token), (200, reply_body))
                args = conn.return_value.request.call_args.args
                self.assertEqual(args[:2], ("POST", "/v1/chat/completions"))
                self.assertNotIn(TOKEN, repr(args))
                self.assertNotIn("chat_template_kwargs", json.loads(args[2]))
                self.assertEqual(json.loads(json.loads(args[2])["messages"][1]["content"]), data)
                self.assertEqual(api("POST", "recommendations", rec)[0], 429)
            self.assertEqual(api("POST", "diagnosis", {"code": "timeout"})[1]["advice"], "Check connectivity.")
            self.assertEqual(conn.call_count, 2)
            stats = self.stats()
            self.assertEqual(stats["limits"]["aiUsed"], 2)
            self.assertEqual(sum(s["tokens"] for s in stats["services"]), 60)
            self.assertNotIn("Synthetic", json.dumps(stats))

    def test_workers_ai_gemma_contract(self):
        ai = proxy.cloud.hosted_ai
        url = urlsplit("https://api.cloudflare.com/client/v4/accounts/example/ai/v1")
        self.enroll()
        with patch.object(ai, "URL", url), patch.object(ai, "MODEL", "@cf/google/gemma-4-26b-a4b-it"), \
                patch.object(ai, "KEY", "provider-key"), patch.object(ai, "HTTPSConnection") as conn:
            response = conn.return_value.getresponse.return_value
            response.status = 200
            for path, body, result in [
                ("diagnosis", {"code": "no_articles"}, {"advice": "Check Usenet retention."}),
                ("recommendations", {"genres": ["Drama"], "count": 1, "mediaType": "any"},
                 {"candidates": [{"title": "Synthetic", "mediaType": "tv", "year": 2020, "artist": "", "reason": "Drama"}]}),
            ]:
                response.read.return_value = json.dumps({"choices": [{"message": {"content": json.dumps(result)}}]}).encode()
                self.assertEqual(api("POST", path, body), (200, result))
                _, target, payload, headers = conn.return_value.request.call_args.args
                self.assertEqual(target, url.path + "/chat/completions")
                self.assertEqual(headers["Authorization"], "Bearer provider-key")
                params = json.loads(payload)
                self.assertFalse(params["chat_template_kwargs"]["enable_thinking"])
                self.assertEqual(json.loads(params["messages"][1]["content"]), body)
                schema = params["response_format"]["json_schema"]["schema"]
                self.assertEqual(schema["required"], list(result))
                if path == "recommendations":
                    array = schema["properties"]["candidates"]
                    self.assertEqual((array["minItems"], array["maxItems"]), (1, 1))
                    self.assertEqual(array["items"]["properties"]["mediaType"]["enum"], ["movie", "tv"])

    @patch("time.time", return_value=1700000000)
    def test_unlimited_total_still_enforces_daily_installation_limit(self, clock):
        ai = proxy.cloud.hosted_ai
        rec = {"genres": ["Drama"], "mediaType": "tv", "count": 1}
        limits = {"aiDaily": None, "aiPerInstall": 200}
        self.assertEqual(api("POST", "admin/limits", dict(limits, aiPerInstall=None), ADMIN)[0], 400)
        self.assertEqual(api("POST", "admin/limits", limits, ADMIN)[0], 200)
        self.assertIsNone(self.stats()["limits"]["aiDaily"])
        with patch.object(ai, "available", return_value=True), \
                patch.object(ai, "generate", return_value=({}, 1)) as generate:
            self.enroll()
            self.assertEqual(api("POST", "recommendations", rec)[0], 200)
            with proxy.cloud.transaction() as db:
                db.execute("UPDATE ai_usage SET used=1000000")
                db.execute("UPDATE activity SET ai=199")
            self.assertEqual(api("POST", "recommendations", rec)[0], 200)
            self.assertEqual(api("POST", "recommendations", rec)[0], 429)
            self.enroll("b" * 64)
            self.assertEqual(api("POST", "recommendations", rec, "b" * 64)[0], 200)
            self.assertEqual(self.stats()["limits"]["aiUsed"], 1000002)
            clock.return_value += 86400
            self.assertEqual(api("POST", "recommendations", rec)[0], 200)
            self.assertEqual(api("POST", "admin/limits", dict(limits, aiDaily=0), ADMIN)[0], 200)
            self.assertEqual(api("POST", "recommendations", rec, "b" * 64)[0], 429)
            self.assertEqual(generate.call_count, 4)
            self.assertEqual(self.stats()["limits"]["aiUsed"], 1)

    def test_ai_quota_cannot_be_overspent_by_concurrent_failures(self):
        self.enroll()
        self.assertEqual(api("POST", "admin/limits", {"aiDaily": 2, "aiPerInstall": 10}, ADMIN)[0], 200)
        rec = {"genres": ["Drama"], "mediaType": "tv", "count": 1}
        with patch.object(proxy.cloud.hosted_ai, "URL", urlsplit("https://example.org/v1")), \
                patch.object(proxy.cloud.hosted_ai, "HTTPSConnection") as conn, ThreadPoolExecutor(8) as pool:
            res = conn.return_value.getresponse.return_value
            res.status = 200
            res.read.return_value = b'{"error":"private provider failure"}'
            calls = list(pool.map(lambda _: api("POST", "recommendations", rec), range(8)))
            self.assertEqual(sorted(status for status, _ in calls), [429] * 6 + [502] * 2)
            self.assertNotIn("private", repr(calls))
            self.assertEqual(self.stats()["limits"]["aiUsed"], 2)
            self.assertEqual(conn.call_count, 2)

    def test_admin_assets(self):
        for path in ("/admin", "/admin/dashboard.js", "/admin/dashboard.css"):
            headers = {}
            body = proxy.application({"REQUEST_METHOD": "GET", "PATH_INFO": path}, lambda _, h: headers.update(h))
            self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
            self.assertNotIn(ADMIN.encode(), b"".join(body))


def tearDownModule():
    directory.cleanup()
