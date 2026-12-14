import sqlite3
import unittest

import pandas as pd

import daily_options_scan as scan


def _closes(symbol, values):
    columns = pd.MultiIndex.from_tuples([(symbol, "Close")])
    return pd.DataFrame({(symbol, "Close"): values}, columns=columns)


class PriceDownloadTests(unittest.TestCase):
    def test_batch_download_is_not_threaded(self):
        calls = []

        def fake_download(*args, **kwargs):
            calls.append((args, kwargs))
            return _closes("AAA", list(range(1, 30)))

        original = scan.yf.download
        scan.yf.download = fake_download
        try:
            scan._batch_download(["AAA", "BBB"])
            scan._one_download("NVDA")
        finally:
            scan.yf.download = original

        self.assertEqual(calls[0][0][0], ["AAA", "BBB"])
        self.assertEqual(calls[1][0][0], "NVDA")
        self.assertFalse(calls[0][1]["threads"])
        self.assertFalse(calls[1][1]["threads"])

    def test_missing_symbol_is_retried_after_backoff(self):
        logs = []
        sleeps = []

        def batch(_symbols):
            return _closes("AAA", list(range(1, 30)))

        def one(symbol):
            self.assertEqual(symbol, "BBB")
            return _closes("BBB", list(range(2, 32)))

        prices = scan.download_prices(
            ["AAA", "BBB"],
            download_batch=batch,
            download_one=one,
            sleep=sleeps.append,
            log=logs.append,
        )

        self.assertEqual(prices["AAA"]["close"], 29)
        self.assertEqual(prices["BBB"]["close"], 31)
        self.assertGreaterEqual(prices["BBB"]["sma20"], 1)
        self.assertEqual(sleeps, [scan.PRICE_RETRY_BACKOFF_SECONDS])
        self.assertTrue(any("Price retry for BBB" in line for line in logs))
        self.assertTrue(any("succeeded" in line for line in logs))
        self.assertFalse(any("Price retry for AAA" in line for line in logs))

    def test_locked_batch_retries_each_symbol(self):
        logs = []
        asked = []

        def batch(_symbols):
            raise sqlite3.OperationalError("database is locked")

        def one(symbol):
            asked.append(symbol)
            return _closes(symbol, list(range(1, 30)))

        prices = scan.download_prices(
            ["NVDA", "WBD"],
            download_batch=batch,
            download_one=one,
            sleep=lambda _seconds: None,
            log=logs.append,
        )

        self.assertEqual(asked, ["NVDA", "WBD"])
        self.assertIsNotNone(prices["NVDA"]["close"])
        self.assertIsNotNone(prices["WBD"]["close"])
        self.assertTrue(any("database is locked" in line for line in logs))
        self.assertTrue(any("Retrying each symbol" in line for line in logs))

    def test_cache_location_is_a_fresh_directory(self):
        cache_dir = scan.configure_yf_cache()
        self.assertTrue(cache_dir.endswith("/") or "yf-tz-" in cache_dir)
        self.assertIn("yf-tz-", cache_dir)
        location = scan.yf.cache._TzDBManager.get_location()
        self.assertEqual(location, cache_dir)
