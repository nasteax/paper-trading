import unittest
from datetime import date, timedelta
from types import SimpleNamespace

from alpaca.trading.enums import OrderSide, PositionIntent, TimeInForce
from alpaca.trading.requests import LimitOrderRequest, MarketOrderRequest

from alpaca_paper import (
    LiveEndpointRefused,
    OrderSubmissionRefused,
    PaperBroker,
    PaperOptionDataClient,
    PaperTradingClient,
    validate_order_payload,
)
from config import (
    MAX_ORDERS_PER_RUN,
    MAX_PREMIUM_PER_CONTRACT,
    TREND_DCA_SYMBOLS,
    WATCHLIST,
)
from paper_trader import (
    choose_contract,
    contract_quantity,
    dca_book_cost,
    evaluate_contract,
    iv_skip_reason,
    kill_switch_reason,
    plan_exits,
    reward_per_dollar,
    score_signal,
    strike_walk,
)


def contract(**overrides):
    row = {
        "symbol": "F251219C00013000",
        "strike": 13.0,
        "open_interest": 500,
        "tradable": True,
        "multiplier": 100,
        "bid": 0.40,
        "ask": 0.45,
        "delta": 0.35,
        "iv": 0.30,
    }
    row.update(overrides)
    return row


class WatchlistTests(unittest.TestCase):
    def test_required_symbols_stay_configured(self):
        for symbol in (
            "SPY", "QQQ", "NVDA", "AAPL", "MSFT", "AMZN", "META", "GOOGL",
            "TSLA", "AMD", "AVGO", "NFLX", "F", "SOFI", "PLTR", "INTC", "BAC",
            "T", "PFE", "NIO", "RIVN", "HOOD", "AAL", "SNAP",
        ):
            self.assertIn(symbol, WATCHLIST)
        self.assertEqual(TREND_DCA_SYMBOLS, ["SPY", "QQQ", "NVDA"])
        self.assertEqual(MAX_PREMIUM_PER_CONTRACT, 100.0)
        self.assertEqual(MAX_ORDERS_PER_RUN, 6)


class SignalTests(unittest.TestCase):
    def test_both_sides_must_agree(self):
        bullish = score_signal(
            ["Ford shares surge after an upgrade", "Analyst approval sends the stock higher"],
            close=13.5,
            sma5=13.0,
            sma20=12.5,
        )
        self.assertEqual(bullish["direction"], "call")
        mixed = score_signal(
            ["Ford shares surge after an upgrade", "Analyst approval sends the stock higher"],
            close=12.4,
            sma5=13.0,
            sma20=12.5,
        )
        self.assertIsNone(mixed["direction"])
        weak = score_signal(["Ford gets one upgrade"], close=13.5, sma5=13.0, sma20=12.5)
        self.assertIsNone(weak["direction"])

    def test_bearish_put(self):
        signal = score_signal(
            ["Shares plunge after a downgrade", "Lawsuit and a guidance cut"],
            close=11.0,
            sma5=12.0,
            sma20=12.5,
        )
        self.assertEqual(signal["direction"], "put")


class ContractTests(unittest.TestCase):
    def test_strike_walk_is_otm_only_past_atm(self):
        self.assertEqual(
            strike_walk(13.0, "call", [11, 12, 13, 14, 15, 16, 17, 18]),
            [13.0, 14.0, 15.0, 16.0, 17.0],
        )
        self.assertEqual(
            strike_walk(13.0, "put", [9, 10, 11, 12, 13, 14]),
            [13.0, 12.0, 11.0, 10.0, 9.0],
        )

    def test_spread_tolerance_for_cheap_options(self):
        ok, _ = evaluate_contract(13, contract(bid=0.40, ask=0.45))
        self.assertIsNone(ok)
        wide, _ = evaluate_contract(13, contract(bid=0.40, ask=0.46))
        self.assertEqual(wide, "wide bid/ask spread")

    def test_premium_cap_and_further_otm(self):
        rows = [
            contract(symbol="EXPENSIVE", strike=13, bid=2.40, ask=2.50, delta=0.50),
            contract(symbol="CHEAP", strike=14, bid=0.70, ask=0.74, delta=0.30),
        ]
        choice, reason = choose_contract(13, "call", rows)
        self.assertIsNone(reason)
        self.assertEqual(choice["symbol"], "CHEAP")
        self.assertLessEqual(choice["premium"], 100)

    def test_all_expensive_is_premium_too_high(self):
        rows = [contract(strike=13, bid=2.40, ask=2.50, delta=0.55)]
        choice, reason = choose_contract(13, "call", rows)
        self.assertIsNone(choice)
        self.assertIn("premium too high", reason)

    def test_open_interest_and_delta(self):
        reason, _ = evaluate_contract(13, contract(open_interest=40))
        self.assertEqual(reason, "open interest under 100")
        reason, _ = evaluate_contract(13, contract(delta=0.24))
        self.assertEqual(reason, "delta below 0.25")
        reason, metrics = evaluate_contract(13, contract(delta=None, strike=13.2))
        self.assertIsNone(reason)
        self.assertIsNotNone(metrics)
        reason, _ = evaluate_contract(13, contract(delta=None, strike=14.5))
        self.assertIn("5%", reason)

    def test_size_to_two_percent_with_multiple_contracts(self):
        self.assertEqual(contract_quantity(100_000, 50, 20_000), 40)
        self.assertEqual(contract_quantity(100_000, 50, 500), 10)
        self.assertEqual(contract_quantity(100_000, 250, 20_000), 8)
        self.assertEqual(contract_quantity(1_000, 100, 200), 0)

    def test_rank_reward_per_premium_dollar(self):
        self.assertGreater(reward_per_dollar(4, 40), reward_per_dollar(5, 90))

    def test_iv_versus_realized(self):
        self.assertIsNone(iv_skip_reason("F", 0.40, 0.30))
        self.assertIn("unusually high", iv_skip_reason("F", 0.70, 0.30))


class SafetyTests(unittest.TestCase):
    def setUp(self):
        self.broker = PaperBroker("dummy-key-id-value", "dummy-secret-value")
        self.reader = PaperTradingClient("dummy-key-id-value", "dummy-secret-value")
        self.data = PaperOptionDataClient("dummy-key-id-value", "dummy-secret-value")

    def test_live_trading_host_is_refused(self):
        with self.assertRaises(LiveEndpointRefused):
            self.broker._request("GET", "/account", base_url="https://api.alpaca.markets")
        with self.assertRaises(LiveEndpointRefused):
            self.reader._request("GET", "/account", base_url="https://api.alpaca.markets")
        with self.assertRaises(LiveEndpointRefused):
            self.data._request("GET", "/options/snapshots", base_url="https://api.alpaca.markets")

    def test_reader_cannot_order(self):
        with self.assertRaises(OrderSubmissionRefused):
            self.reader.post("/orders", {"symbol": "SPY", "qty": 1, "side": "buy", "type": "market"})

    def test_data_client_cannot_order(self):
        with self.assertRaises(OrderSubmissionRefused):
            self.data.post("/orders", {"symbol": "SPY"})

    def test_sell_to_open_is_refused_before_any_network(self):
        payload = LimitOrderRequest(
            symbol="F251219C00014000",
            qty=1,
            side=OrderSide.SELL,
            time_in_force=TimeInForce.DAY,
            limit_price=0.40,
            position_intent=PositionIntent.SELL_TO_OPEN,
            client_order_id="bad-short",
        ).to_request_fields()
        with self.assertRaises(OrderSubmissionRefused):
            validate_order_payload(payload)
        with self.assertRaises(OrderSubmissionRefused):
            self.broker.post("/orders", payload)

    def test_buy_to_open_payload_is_allowed(self):
        payload = LimitOrderRequest(
            symbol="F251219C00014000",
            qty=4,
            side=OrderSide.BUY,
            time_in_force=TimeInForce.DAY,
            limit_price=0.45,
            position_intent=PositionIntent.BUY_TO_OPEN,
            client_order_id="opt-F-20261214",
        ).to_request_fields()
        validate_order_payload(payload)

    def test_equity_notional_buy_is_allowed(self):
        payload = MarketOrderRequest(
            symbol="SPY",
            notional=33.33,
            side=OrderSide.BUY,
            time_in_force=TimeInForce.DAY,
            client_order_id="dca-SPY-20261214",
        ).to_request_fields()
        validate_order_payload(payload)


class BookTests(unittest.TestCase):
    def test_dca_cap_uses_filled_buys_only(self):
        orders = [
            SimpleNamespace(
                client_order_id="dca-SPY-20261201",
                side="buy",
                status="filled",
                filled_qty="1",
                filled_avg_price="500",
                notional=None,
            ),
            SimpleNamespace(
                client_order_id="tr-SPY-b-20261201",
                side="buy",
                status="filled",
                filled_qty="2",
                filled_avg_price="500",
                notional=None,
            ),
        ]
        self.assertEqual(dca_book_cost(orders), 500)

    def test_exit_rules(self):
        today = date(2026, 12, 14)
        soon = (today + timedelta(days=3)).strftime("%y%m%d")
        later = (today + timedelta(days=20)).strftime("%y%m%d")
        positions = [
            SimpleNamespace(
                symbol=f"F{soon}C00013000",
                qty="1",
                unrealized_plpc="0.10",
                current_price="0.40",
                asset_class="us_option",
            ),
            SimpleNamespace(
                symbol=f"F{later}C00013000",
                qty="2",
                unrealized_plpc="0.60",
                current_price="0.80",
                asset_class="us_option",
            ),
            SimpleNamespace(
                symbol=f"F{later}P00013000",
                qty="1",
                unrealized_plpc="-0.55",
                current_price="0.20",
                asset_class="us_option",
            ),
        ]
        exits = {item["symbol"]: item for item in plan_exits(positions, today)}
        self.assertEqual(exits[f"F{soon}C00013000"]["action"], "close")
        self.assertEqual(exits[f"F{later}C00013000"]["action"], "close")
        self.assertIn("take profit", exits[f"F{later}C00013000"]["reason"])
        self.assertIn("stop loss", exits[f"F{later}P00013000"]["reason"])

    def test_kill_switch_reads_false(self):
        import os
        previous = os.environ.get("TRADING_ENABLED")
        os.environ["TRADING_ENABLED"] = "false"
        try:
            self.assertIn("TRADING_ENABLED=false", kill_switch_reason())
        finally:
            if previous is None:
                os.environ.pop("TRADING_ENABLED", None)
            else:
                os.environ["TRADING_ENABLED"] = previous


if __name__ == "__main__":
    unittest.main()
