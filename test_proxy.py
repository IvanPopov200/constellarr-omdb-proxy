import json
import os
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import patch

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
        with patch.object(proxy, "get", return_value=reply(200, MOVIE)) as get:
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


def tearDownModule():
    directory.cleanup()
