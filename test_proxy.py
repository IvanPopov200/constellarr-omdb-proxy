import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch


class SharedCacheTest(unittest.TestCase):
    def test_duplicates_and_quota(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
            "CACHE_DB": directory + "/cache",
            "OMDB_API_KEY": "upstream", "OMDB_DAILY_BUDGET": "1",
        }):
            import proxy

            def request(title):
                return proxy.handle({"REQUEST_METHOD": "GET", "PATH_INFO": "/",
                                     "QUERY_STRING": "i=" + title})[0]

            with patch.object(proxy, "upstream", return_value=(200, {"Response": "True"})) as fetch:
                with ThreadPoolExecutor(4) as pool:
                    statuses = list(pool.map(request, ["tt0133093"] * 4))
                self.assertEqual(statuses, ["200 OK"] * 4)
                self.assertEqual(request("tt0133094"), "429 Too Many Requests")
                self.assertEqual(request("tt0133093"), "200 OK")
                fetch.assert_called_once_with("i=tt0133093")
