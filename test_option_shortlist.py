import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

from option_shortlist import private_output_allowed, shortlist_rows

NOW = datetime(2026, 12, 14, 16, tzinfo=timezone.utc)


def snapshot(bid=".95", ask=".99", age=10, size=1):
    return SimpleNamespace(latest_quote=SimpleNamespace(
        bid_price=bid, ask_price=ask, timestamp=NOW - timedelta(minutes=age),
        bid_size=size, ask_size=size,
    ))


class OptionShortlistTests(unittest.TestCase):
    def test_inclusive_all_in_cap_at_ask(self):
        got = shortlist_rows("SPY", {
            "SPY270115C00700000": snapshot(),
            "SPY270115C00701000": snapshot(ask="1.00"),
            "SPY270115P00700000": snapshot(ask=".9935"),
        }, NOW)
        self.assertEqual([row[0] for row in got], [Decimal("99.65"), Decimal("100.00")])

    def test_rejects_invalid_contract_and_quote(self):
        self.assertFalse(shortlist_rows("SPY", {
            "SPY270115C00700000": snapshot(age=31),
            "SPY270115C00701000": snapshot(bid=".50"),
            "SPY270115C00702000": snapshot(bid=".99", ask=".95"),
            "SPY270115C00703000": snapshot(age=-1),
            "SPY270115C00704000": snapshot(size=0),
            "SPY261218C00700000": snapshot(),
            "SPY270219C00700000": snapshot(),
            "SPY1270115C00700000": snapshot(),
        }, NOW))

    def test_caps_two_per_side_and_sorts_low_cost_first(self):
        got = shortlist_rows("SPY", {
            "SPY270115C00700000": snapshot(),
            "SPY270115C00701000": snapshot(bid=".80", ask=".84"),
            "SPY270115C00702000": snapshot(bid=".87", ask=".90"),
            "SPY270115P00703000": snapshot(),
        }, NOW)
        self.assertEqual([row[0] for row in got], list(map(Decimal, ("84.65", "90.65", "99.65"))))

    def test_public_workflow_has_no_private_output(self):
        self.assertTrue(private_output_allowed({}))
        self.assertFalse(private_output_allowed({"GITHUB_ACTIONS": "true"}))
        self.assertFalse(private_output_allowed({"GITHUB_ACTIONS": "true", "PAPER_REPO_PRIVATE": "false"}))
        self.assertTrue(private_output_allowed({"GITHUB_ACTIONS": "true", "PAPER_REPO_PRIVATE": "true"}))
