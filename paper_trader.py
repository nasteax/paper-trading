"""Paper-only auto trader.

Orders go only to https://paper-api.alpaca.markets. Option quotes are read
from the market-data host. Sell-to-open and live trading hosts are refused.
"""

import json
import os
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from alpaca.common.enums import Sort
from alpaca.data.enums import OptionsFeed
from alpaca.data.requests import OptionSnapshotRequest
from alpaca.trading.enums import (
    AssetClass,
    AssetStatus,
    ContractType,
    OrderSide,
    PositionIntent,
    QueryOrderStatus,
    TimeInForce,
)
from alpaca.trading.requests import (
    GetAssetsRequest,
    GetOptionContractsRequest,
    GetOrdersRequest,
    LimitOrderRequest,
    MarketOrderRequest,
)

from alpaca_paper import (
    _redact,
    paper_credentials,
    plain_value,
    PaperBroker,
    PaperOptionDataClient,
    validate_order_payload,
)
from config import (
    DCA_DAILY_DOLLARS,
    DCA_FRACTION,
    DCA_MIN_SLICE,
    DEFAULT_IV_CAP,
    FALLBACK_SYMBOL,
    EXIT_DTE,
    IV_CAP,
    IV_TO_REALIZED_MAX,
    MAX_DTE,
    MAX_ORDERS_PER_RUN,
    MAX_OTM_STEPS,
    MAX_STOCK_NAMES,
    MAX_PREMIUM_PER_CONTRACT,
    MAX_SPREAD_FRACTION,
    MAX_STRIKE_DISTANCE,
    MIN_ABS_DELTA,
    MIN_DTE,
    MIN_OPEN_INTEREST,
    MIN_SPREAD_TOLERANCE,
    MOMENTUM_BAND,
    OPTIONS_RISK_FRACTION,
    OPTIONS_TRADE_FRACTION,
    STOP_LOSS,
    STRONG_SENTIMENT,
    TAKE_PROFIT,
    TREND_FRACTION,
    WATCHLIST,
)

ET = ZoneInfo("America/New_York")
SCAN_PATH = "scan_results.json"
INACTIVE_STATUSES = {"rejected", "canceled", "cancelled", "expired", "suspended"}
FILLED_STATUSES = {"filled", "partially_filled"}

BULLISH_TERMS = (
    "upgrade",
    "upgraded",
    "beat estimates",
    "beats estimates",
    "beats",
    "surge",
    "surged",
    "soars",
    "soared",
    "soar",
    "raises guidance",
    "raised guidance",
    "outperform",
    "breakthrough",
    "approved",
    "approval",
    "partnership",
    "rally",
    "rallies",
    "bullish",
    "jumps",
    "jumped",
    "all-time high",
    "price target raised",
    "buy rating",
)
BEARISH_TERMS = (
    "downgrade",
    "downgraded",
    "miss",
    "misses",
    "missed",
    "plunge",
    "plunged",
    "plunges",
    "layoff",
    "layoffs",
    "lawsuit",
    "probe",
    "recall",
    "recalled",
    "bearish",
    "warning",
    "fraud",
    "investigation",
    "bankruptcy",
    "default",
    "slump",
    "slumps",
    "disappoints",
    "disappointed",
    "selloff",
    "guidance cut",
    "cuts guidance",
    "price target cut",
)


def public_error(exc):
    """Safe to print. Status and a short Alpaca message, never a credential."""
    status = getattr(exc, "status_code", None)
    message = ""
    try:
        message = str(exc.message)
    except Exception:
        message = ""
    message = re.sub(r"\s+", " ", message).strip()[:180]
    redacted = _redact(message)
    if status and redacted:
        return f"HTTP {status}: {redacted}"
    if isinstance(status, int):
        return f"HTTP {status}"
    return "request failed"


def _term_hits(text, terms):
    count = 0
    for term in terms:
        if " " in term or "-" in term:
            if term in text:
                count += 1
        elif re.search(rf"\b{re.escape(term)}\b", text):
            count += 1
    return count


def headline_titles(headlines):
    titles = []
    for item in headlines or []:
        if isinstance(item, dict):
            titles.append(str(item.get("title") or ""))
        elif isinstance(item, (list, tuple)) and item:
            titles.append(str(item[0]))
        else:
            titles.append(str(item))
    return titles


def sentiment_score(headlines):
    score = 0
    for title in headline_titles(headlines):
        text = title.lower()
        score += _term_hits(text, BULLISH_TERMS) - _term_hits(text, BEARISH_TERMS)
    return score


def score_signal(headlines, close, sma5, sma20):
    sentiment = sentiment_score(headlines)
    if close is None or not sma5 or not sma20:
        return {
            "direction": None,
            "sentiment": sentiment,
            "momentum": "unclear",
            "strength": 0.0,
            "reason": "signal not strong enough (not enough price history)",
        }
    up = close > sma5 * (1 + MOMENTUM_BAND) and close > sma20 * (1 + MOMENTUM_BAND)
    down = close < sma5 * (1 - MOMENTUM_BAND) and close < sma20 * (1 - MOMENTUM_BAND)
    move = abs(close / sma20 - 1) * 100
    if sentiment >= STRONG_SENTIMENT and up:
        return {
            "direction": "call",
            "sentiment": sentiment,
            "momentum": "bullish",
            "strength": abs(sentiment) + move,
            "reason": (
                f"strong bullish: sentiment {sentiment:+d}, "
                "close above the 5-day and 20-day averages"
            ),
        }
    if sentiment <= -STRONG_SENTIMENT and down:
        return {
            "direction": "put",
            "sentiment": sentiment,
            "momentum": "bearish",
            "strength": abs(sentiment) + move,
            "reason": (
                f"strong bearish: sentiment {sentiment:+d}, "
                "close below the 5-day and 20-day averages"
            ),
        }
    if up:
        momentum = "bullish"
    elif down:
        momentum = "bearish"
    else:
        momentum = "unclear"
    return {
        "direction": None,
        "sentiment": sentiment,
        "momentum": momentum,
        "strength": 0.0,
        "reason": (
            "signal not strong enough "
            f"(sentiment {sentiment:+d}, momentum {momentum})"
        ),
    }


def strike_walk(spot, right, strikes):
    unique = sorted({float(strike) for strike in strikes})
    if not unique or not spot or spot <= 0:
        return []
    atm = min(unique, key=lambda strike: (abs(strike - spot), strike))
    if right == "call":
        further = [strike for strike in unique if strike > atm]
    else:
        further = [strike for strike in unique if strike < atm]
        further.reverse()
    return [atm] + further[:MAX_OTM_STEPS]


def round_option_price(price):
    return round(float(price) + 1e-9, 2)


def spread_limit(mid):
    if mid < 1:
        return max(MAX_SPREAD_FRACTION * mid, MIN_SPREAD_TOLERANCE)
    return MAX_SPREAD_FRACTION * mid


def evaluate_contract(spot, row):
    """Return (rejection, metrics). rejection is None when the contract qualifies."""
    if not row.get("tradable", True):
        return "contract is not tradable", None
    open_interest = row.get("open_interest")
    if open_interest is None:
        return "open interest unavailable", None
    if open_interest < MIN_OPEN_INTEREST:
        return "open interest under 100", None
    bid = row.get("bid")
    ask = row.get("ask")
    if bid is None or ask is None or bid <= 0 or ask <= 0 or ask < bid:
        return "no usable bid/ask", None
    mid = (bid + ask) / 2.0
    spread = ask - bid
    if spread > spread_limit(mid) + 1e-9:
        return "wide bid/ask spread", None
    limit = round_option_price(mid)
    multiplier = float(row.get("multiplier") or 100)
    premium = limit * multiplier
    if limit <= 0 or premium - 1e-6 > MAX_PREMIUM_PER_CONTRACT:
        return "premium too high", None
    delta = row.get("delta")
    distance = abs(float(row["strike"]) - spot) / spot if spot else 1
    if delta is None:
        if distance > MAX_STRIKE_DISTANCE + 1e-9:
            return "no greeks and strike is more than 5% from spot", None
        delta_value = 0.0
    else:
        delta_value = abs(float(delta))
        if delta_value < MIN_ABS_DELTA:
            return "delta below 0.25", None
    return None, {
        "symbol": row["symbol"],
        "strike": float(row["strike"]),
        "limit": limit,
        "premium": premium,
        "delta": delta_value,
        "distance": distance,
        "iv": row.get("iv"),
    }


def rejection_summary(reasons):
    if not reasons:
        return "no contract in the 14–35 day window"
    unique = []
    for reason in reasons:
        if reason not in unique:
            unique.append(reason)
    if unique == ["premium too high"]:
        return "premium too high"
    if "premium too high" in unique:
        others = [reason for reason in unique if reason != "premium too high"]
        return "premium too high; also " + "; ".join(others[:2])
    if any(reason == "wide bid/ask spread" for reason in unique):
        return "wide bid/ask spread"
    if any("open interest" in reason for reason in unique):
        return "open interest under 100"
    return unique[0]


def choose_contract(spot, right, rows):
    """Pick the cheapest qualifying contract on the strike walk."""
    if not rows:
        return None, "no contract in the 14–35 day window"
    strikes = strike_walk(spot, right, [row["strike"] for row in rows])
    by_strike = {}
    for row in rows:
        by_strike.setdefault(float(row["strike"]), []).append(row)
    reasons = []
    qualified = []
    for strike in strikes:
        for row in by_strike.get(float(strike), []):
            reason, metrics = evaluate_contract(spot, row)
            if reason:
                reasons.append(reason)
            else:
                qualified.append(metrics)
    if not qualified:
        return None, rejection_summary(reasons)
    qualified.sort(key=lambda item: (item["premium"], -item["delta"], item["distance"]))
    return qualified[0], None


def iv_skip_reason(symbol, atm_iv, realized):
    if atm_iv is None or atm_iv <= 0:
        return None
    if realized and realized >= 0.05:
        if atm_iv > IV_TO_REALIZED_MAX * realized:
            return (
                f"ATM IV {atm_iv:.0%} is unusually high versus "
                f"20-day realized vol {realized:.0%}"
            )
        return None
    cap = IV_CAP.get(symbol, DEFAULT_IV_CAP)
    if atm_iv > cap:
        return f"ATM IV {atm_iv:.0%} is above the {cap:.0%} cap for {symbol}"
    return None


def contract_quantity(equity, premium, risk_remaining):
    if equity <= 0 or premium <= 0 or risk_remaining <= 0:
        return 0
    budget = min(OPTIONS_TRADE_FRACTION * equity, risk_remaining)
    return int(budget // premium)


def reward_per_dollar(strength, premium):
    if premium <= 0:
        return 0.0
    return strength / premium


def kill_switch_reason():
    reasons = []
    env_value = os.environ.get("TRADING_ENABLED")
    if env_value is not None and env_value.strip().lower() in {"false", "0", "no", "off"}:
        reasons.append("repository variable TRADING_ENABLED=false")
    if os.path.exists("TRADING_ENABLED"):
        text = open("TRADING_ENABLED", encoding="utf-8").read().strip().lower()
        if text in {"false", "0", "no", "off"}:
            reasons.append("TRADING_ENABLED file is false")
    return "; ".join(reasons)


def occ_parts(symbol):
    match = re.fullmatch(r"([A-Z]{1,6})(\d{6})([CP])(\d{8})", str(symbol or ""))
    if not match:
        return None
    return {
        "underlying": match.group(1),
        "expiration": datetime.strptime(match.group(2), "%y%m%d").date(),
        "right": match.group(3),
        "strike": int(match.group(4)) / 1000.0,
    }


def order_client_id(order):
    return str(getattr(order, "client_order_id", "") or "")


def order_is_inactive(order):
    return plain_value(getattr(order, "status", "")) in INACTIVE_STATUSES


def blocking_order(orders, client_order_id):
    for order in orders:
        if order_client_id(order) == client_order_id and not order_is_inactive(order):
            return order
    return None


def filled_sleeve_qty(orders, prefix):
    bought = 0.0
    sold = 0.0
    for order in orders:
        if not order_client_id(order).startswith(prefix):
            continue
        if plain_value(getattr(order, "status", "")) not in FILLED_STATUSES:
            continue
        qty = float(getattr(order, "filled_qty", 0) or 0)
        side = plain_value(getattr(order, "side", ""))
        if side == "buy":
            bought += qty
        elif side == "sell":
            sold += qty
    return max(0.0, bought - sold)


def _row_numbers(row):
    source = row or {}
    return {
        "close": _float_or_none(source.get("close")),
        "sma5": _float_or_none(source.get("sma5")),
        "sma20": _float_or_none(source.get("sma20")),
        "momentum_20d": _float_or_none(source.get("momentum_20d")),
    }


def is_uptrend(close, sma5, sma20):
    """Close is above the 20-day average and the 5-day average is too."""
    if close is None or sma5 is None or sma20 is None:
        return False
    return close > sma20 and sma5 > sma20


def rank_uptrends(rows_by_symbol, fractionable):
    """Fractionable names in an uptrend, strongest 20-day momentum first, at most 10."""
    ranked = []
    for symbol in fractionable:
        numbers = _row_numbers(rows_by_symbol.get(symbol))
        if not is_uptrend(numbers["close"], numbers["sma5"], numbers["sma20"]):
            continue
        if numbers["momentum_20d"] is None:
            continue
        ranked.append((numbers["momentum_20d"], symbol))
    ranked.sort(key=lambda item: (-item[0], item[1]))
    return [symbol for _, symbol in ranked[:MAX_STOCK_NAMES]]


def split_dollars(symbols, dollars):
    """Equal slices of at least about DCA_MIN_SLICE, capped at MAX_STOCK_NAMES."""
    if not symbols or dollars <= 0:
        return []
    count = min(len(symbols), MAX_STOCK_NAMES, max(1, int(dollars // DCA_MIN_SLICE)))
    chosen = list(symbols[:count])
    cents = int(round(dollars * 100))
    base, extra = divmod(cents, count)
    amounts = [(base + (1 if index < extra else 0)) / 100.0 for index in range(count)]
    return list(zip(chosen, amounts))


def daily_buy_plan(ranked_symbols, dollars, fallback_ok):
    """Split the daily dollars, or buy the fallback when nobody is in an uptrend."""
    if ranked_symbols:
        return split_dollars(ranked_symbols, dollars), "uptrends"
    if fallback_ok and dollars >= 1:
        return [(FALLBACK_SYMBOL, round(float(dollars), 2))], "fallback"
    return [], "none"


def daily_buy_id_day(client_order_id):
    text = str(client_order_id or "")
    if not text.startswith("dca-"):
        return None
    tail = text.rsplit("-", 1)[-1]
    if len(tail) == 8 and tail.isdigit():
        return tail
    return None


def order_et_day(order):
    submitted = getattr(order, "submitted_at", None)
    if submitted is None:
        return None
    if submitted.tzinfo is None:
        submitted = submitted.replace(tzinfo=timezone.utc)
    return submitted.astimezone(ET).strftime("%Y%m%d")


def daily_buys_already_ran(orders, day):
    """True when this bot already has a filled or open daily buy for this trading day."""
    for order in orders:
        client_order_id = order_client_id(order)
        if not client_order_id.startswith("dca-"):
            continue
        if order_is_inactive(order):
            continue
        if daily_buy_id_day(client_order_id) == day or order_et_day(order) == day:
            return True
    return False


def trend_budget_each(equity, names):
    if equity <= 0 or not names:
        return {}
    each = TREND_FRACTION * equity / len(names)
    return {symbol: each for symbol in names}


def symbols_with_trend_shares(orders, positions):
    found = set()
    for order in orders:
        client_order_id = order_client_id(order)
        if not client_order_id.startswith("tr-"):
            continue
        parts = client_order_id.split("-")
        if len(parts) >= 2 and parts[1]:
            found.add(parts[1])
    held = []
    for symbol in sorted(found):
        qty = min(filled_sleeve_qty(orders, f"tr-{symbol}-"), long_qty(positions, symbol))
        if qty > 0:
            held.append(symbol)
    return held


def dca_book_cost(orders):
    total = 0.0
    for order in orders:
        if not order_client_id(order).startswith("dca-"):
            continue
        if plain_value(getattr(order, "side", "")) != "buy":
            continue
        if plain_value(getattr(order, "status", "")) not in FILLED_STATUSES:
            continue
        qty = float(getattr(order, "filled_qty", 0) or 0)
        price = float(getattr(order, "filled_avg_price", 0) or 0)
        if qty > 0 and price > 0:
            total += qty * price
            continue
        notional = getattr(order, "notional", None)
        if notional:
            total += float(notional)
    return total


def long_qty(positions, symbol):
    for position in positions:
        if str(getattr(position, "symbol", "")) != symbol:
            continue
        qty = float(getattr(position, "qty", 0) or 0)
        if qty > 0:
            return qty
    return 0.0


def option_symbols_by_underlying(positions):
    held = {}
    for position in positions:
        symbol = str(getattr(position, "symbol", ""))
        parts = occ_parts(symbol)
        qty = float(getattr(position, "qty", 0) or 0)
        asset = plain_value(getattr(position, "asset_class", ""))
        if qty <= 0 or (parts is None and asset not in {"us_option", "option"}):
            continue
        if qty > 0 and parts:
            held.setdefault(parts["underlying"], []).append(position)
    return held


def options_risk(positions):
    total = 0.0
    for position in positions:
        symbol = str(getattr(position, "symbol", ""))
        if occ_parts(symbol) is None and plain_value(getattr(position, "asset_class", "")) not in {
            "us_option",
            "option",
        }:
            continue
        if float(getattr(position, "qty", 0) or 0) <= 0:
            continue
        basis = getattr(position, "cost_basis", None)
        if basis not in (None, ""):
            total += abs(float(basis))
            continue
        market_value = getattr(position, "market_value", None)
        if market_value not in (None, ""):
            total += abs(float(market_value))
    return total


def pl_fraction(value):
    if value in (None, ""):
        return None
    number = float(value)
    if abs(number) > 3:
        return number / 100.0
    return number


def load_scan(path=SCAN_PATH):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as handle:
        payload = json.load(handle)
    return list(payload.get("symbols") or [])


def _float_or_none(value):
    if value in (None, ""):
        return None
    return float(value)


def row_by_symbol(rows):
    return {row["symbol"]: row for row in rows if row.get("symbol")}


def _contract_rows(contracts, snapshots):
    rows = []
    for contract in contracts:
        snapshot = snapshots.get(contract.symbol) if snapshots else None
        quote = getattr(snapshot, "latest_quote", None) if snapshot else None
        greeks = getattr(snapshot, "greeks", None) if snapshot else None
        bid = ask = delta = iv = None
        if quote is not None:
            bid = _float_or_none(getattr(quote, "bid_price", None))
            ask = _float_or_none(getattr(quote, "ask_price", None))
        if greeks is not None and getattr(greeks, "delta", None) is not None:
            delta = abs(float(greeks.delta))
        if snapshot is not None and getattr(snapshot, "implied_volatility", None) is not None:
            iv = float(snapshot.implied_volatility)
        try:
            open_interest = (
                int(float(contract.open_interest))
                if contract.open_interest not in (None, "")
                else None
            )
        except (TypeError, ValueError):
            open_interest = None
        try:
            multiplier = float(contract.multiplier or contract.size or 100)
        except (TypeError, ValueError):
            multiplier = 100.0
        rows.append(
            {
                "symbol": contract.symbol,
                "strike": float(contract.strike_price),
                "expiration": contract.expiration_date,
                "open_interest": open_interest,
                "tradable": bool(contract.tradable),
                "multiplier": multiplier,
                "bid": bid,
                "ask": ask,
                "delta": delta,
                "iv": iv,
            }
        )
    return rows


def fetch_contracts(broker, symbol, right, spot, today):
    start = today + timedelta(days=MIN_DTE)
    end = today + timedelta(days=MAX_DTE)
    request = GetOptionContractsRequest(
        underlying_symbols=[symbol],
        status=AssetStatus.ACTIVE,
        expiration_date_gte=start.isoformat(),
        expiration_date_lte=end.isoformat(),
        type=ContractType.CALL if right == "call" else ContractType.PUT,
        strike_price_gte=f"{spot * 0.85:.2f}",
        strike_price_lte=f"{spot * 1.15:.2f}",
        limit=1000,
    )
    response = broker.get_option_contracts(request)
    contracts = list(response.option_contracts or [])
    if not contracts:
        return []
    nearest = min(contract.expiration_date for contract in contracts)
    return [contract for contract in contracts if contract.expiration_date == nearest]


def fetch_snapshots(data_client, symbols):
    if not symbols:
        return {}
    request = OptionSnapshotRequest(
        symbol_or_symbols=list(symbols),
        feed=OptionsFeed.INDICATIVE,
    )
    snapshots = data_client.get_option_snapshot(request) or {}
    return snapshots


class RunState:
    def __init__(self):
        self.placed = 0
        self.decisions = []
        self.orders = []
        self.options_blocked = None

    def room(self):
        return self.placed < MAX_ORDERS_PER_RUN

    def add(self, text):
        self.decisions.append(text)

    def record_order(self, sleeve, symbol, detail, status, reason):
        self.placed += 1
        self.orders.append(
            {
                "sleeve": sleeve,
                "symbol": symbol,
                "detail": detail,
                "status": status,
                "reason": reason,
            }
        )


def _position_guard(data, positions):
    symbol = str(data.get("symbol") or "")
    side = plain_value(data.get("side"))
    if side != "sell":
        return
    held = long_qty(positions, symbol)
    qty = float(data.get("qty") or 0)
    if qty > held + 1e-6:
        from alpaca_paper import OrderSubmissionRefused

        raise OrderSubmissionRefused(
            "Refusing a sell larger than the open long position."
        )


def submit_order(broker, request, positions):
    data = request.to_request_fields()
    validate_order_payload(data)
    _position_guard(data, positions)
    return broker.submit_order(request)


def _options_level(account):
    approved = getattr(account, "options_approved_level", None)
    trading = getattr(account, "options_trading_level", None)
    if approved is not None:
        return int(approved)
    if trading is not None:
        return int(trading)
    return None


def _looks_like_options_permission(message):
    text = message.lower()
    if "option" not in text:
        return False
    return any(
        word in text
        for word in ("not enabled", "not authorized", "not allowed", "level", "permission", "denied")
    )


def plan_exits(positions, today):
    exits = []
    for position in positions:
        symbol = str(getattr(position, "symbol", ""))
        parts = occ_parts(symbol)
        qty = float(getattr(position, "qty", 0) or 0)
        if parts is None or qty <= 0:
            continue
        fraction = pl_fraction(getattr(position, "unrealized_plpc", None))
        dte = (parts["expiration"] - today).days
        if fraction is not None and fraction >= TAKE_PROFIT:
            reason = f"take profit at {fraction:+.0%}"
        elif fraction is not None and fraction <= -STOP_LOSS:
            reason = f"stop loss at {fraction:+.0%}"
        elif dte <= EXIT_DTE:
            reason = f"{dte} days left to expiry"
        else:
            exits.append(
                {
                    "symbol": symbol,
                    "underlying": parts["underlying"],
                    "action": "hold",
                    "reason": f"hold ({dte} days left, P/L {fraction if fraction is not None else 'n/a'})",
                    "qty": int(qty),
                }
            )
            continue
        exits.append(
            {
                "symbol": symbol,
                "underlying": parts["underlying"],
                "action": "close",
                "reason": reason,
                "qty": int(qty),
                "limit_hint": _float_or_none(getattr(position, "current_price", None)),
            }
        )
    return exits


def place_exits(state, broker, data_client, positions, orders, today, day, stopped):
    for item in plan_exits(positions, today):
        if item["action"] != "close":
            state.add(f"{item['underlying']} option exit: {item['reason']}.")
            continue
        if item["qty"] < 1:
            state.add(f"{item['underlying']} option exit: skipped, quantity is not a whole contract.")
            continue
        if not state.room():
            state.add(
                f"{item['underlying']} option exit: skipped, order cap ({MAX_ORDERS_PER_RUN}) reached. {item['reason']}."
            )
            continue
        client_order_id = f"x-{item['underlying']}-{day}"[:48]
        if blocking_order(orders, client_order_id):
            state.add(f"{item['underlying']} option exit: skipped, an exit order already exists today.")
            continue
        limit = item.get("limit_hint")
        try:
            snapshots = fetch_snapshots(data_client, [item["symbol"]])
            snapshot = snapshots.get(item["symbol"])
            quote = getattr(snapshot, "latest_quote", None) if snapshot else None
            if quote is not None and quote.bid_price and quote.ask_price:
                limit = round_option_price((float(quote.bid_price) + float(quote.ask_price)) / 2.0)
        except Exception:
            pass
        if not limit or limit <= 0:
            state.add(
                f"{item['underlying']} option exit: skipped, no mid price for a limit. {item['reason']}."
            )
            continue
        if stopped:
            state.add(
                f"{item['underlying']} option exit: would sell {item['qty']} at ${limit:.2f}. "
                "Not sent because the kill switch is on. "
                f"{item['reason']}."
            )
            continue
        request = LimitOrderRequest(
            symbol=item["symbol"],
            qty=item["qty"],
            side=OrderSide.SELL,
            time_in_force=TimeInForce.DAY,
            limit_price=round_option_price(limit),
            client_order_id=client_order_id,
            position_intent=PositionIntent.SELL_TO_CLOSE,
        )
        try:
            order = submit_order(broker, request, positions)
        except Exception as exc:
            state.add(
                f"{item['underlying']} option exit: skipped, order rejected ({public_error(exc)})."
            )
            continue
        status = plain_value(getattr(order, "status", "")) or "submitted"
        detail = f"sell {item['qty']} {item['symbol']} limit ${round_option_price(limit):.2f}"
        state.record_order("options-exit", item["underlying"], detail, status, item["reason"])
        state.add(
            f"{item['underlying']} option exit: placed {detail}, status {status}. {item['reason']}."
        )


def load_fractionable(broker, symbols):
    assets = broker.get_all_assets(
        GetAssetsRequest(status=AssetStatus.ACTIVE, asset_class=AssetClass.US_EQUITY)
    )
    wanted = set(symbols)
    fractionable = set()
    for asset in assets or []:
        symbol = str(getattr(asset, "symbol", ""))
        if symbol not in wanted:
            continue
        if getattr(asset, "fractionable", False) and getattr(asset, "tradable", False):
            fractionable.add(symbol)
    return fractionable


def _market_order(state, broker, positions, orders, stopped, request, sleeve, symbol, detail, reason):
    if not state.room():
        state.add(f"{symbol} {sleeve}: skipped, order cap ({MAX_ORDERS_PER_RUN}) reached.")
        return False
    client_order_id = str(getattr(request, "client_order_id", "") or "")
    if client_order_id and blocking_order(orders, client_order_id):
        state.add(f"{symbol} {sleeve}: skipped, an order with this id already exists today.")
        return False
    if stopped:
        state.add(
            f"{symbol} {sleeve}: would {detail}. Not sent because the kill switch is on. {reason}."
        )
        return False
    try:
        order = submit_order(broker, request, positions)
    except Exception as exc:
        state.add(f"{symbol} {sleeve}: skipped, order rejected ({public_error(exc)}).")
        return False
    status = plain_value(getattr(order, "status", "")) or "submitted"
    state.record_order(sleeve, symbol, detail, status, reason)
    state.add(f"{symbol} {sleeve}: placed {detail}, status {status}. {reason}.")
    orders.append(order)
    return True


def place_trend_sleeve(state, broker, positions, orders, by_symbol, fractionable, equity, day, stopped):
    ranked = rank_uptrends(by_symbol, fractionable)
    budgets = trend_budget_each(equity, ranked)
    held = symbols_with_trend_shares(orders, positions)
    if ranked:
        each = next(iter(budgets.values()))
        state.add(
            "Trend book: {names}. Equal weight ${each:,.2f} each "
            "({pct:.0%} of equity in total).".format(
                names=", ".join(ranked),
                each=each,
                pct=TREND_FRACTION,
            )
        )
    else:
        state.add("Trend book: no qualifying uptrend.")
    for symbol in list(dict.fromkeys(list(ranked) + held)):
        numbers = _row_numbers(by_symbol.get(symbol))
        close = numbers["close"]
        sma20 = numbers["sma20"]
        if close is None or sma20 is None or close <= 0:
            state.add(f"{symbol} trend: skipped, not enough price history.")
            continue
        trend_qty = min(
            filled_sleeve_qty(orders, f"tr-{symbol}-"),
            long_qty(positions, symbol),
        )
        current_value = trend_qty * close
        target_value = budgets.get(symbol, 0.0)
        if symbol in budgets and current_value + 1 < target_value:
            notional = round(target_value - current_value, 2)
            reason = "top uptrend, below the equal-weight target"
            request = MarketOrderRequest(
                symbol=symbol,
                notional=notional,
                side=OrderSide.BUY,
                time_in_force=TimeInForce.DAY,
                client_order_id=f"tr-{symbol}-b-{day}"[:48],
            )
            _market_order(
                state, broker, positions, orders, stopped, request,
                "trend", symbol, f"buy ${notional:,.2f} notional", reason,
            )
            continue
        if symbol in budgets and current_value <= target_value + 1:
            state.add(f"{symbol} trend: already at the equal-weight target.")
            continue
        if current_value < 1:
            state.add(f"{symbol} trend: no trend shares to sell.")
            continue
        sell_value = current_value if symbol not in budgets else current_value - target_value
        qty = round(min(trend_qty, sell_value / close), 6)
        if qty * close < 1:
            state.add(f"{symbol} trend: already at the equal-weight target.")
            continue
        if close < sma20:
            reason = "close is below the 20-day average"
        elif symbol not in budgets:
            reason = "outside the top 10 uptrends"
        else:
            reason = "trend weight above the equal-weight target"
        request = MarketOrderRequest(
            symbol=symbol,
            qty=qty,
            side=OrderSide.SELL,
            time_in_force=TimeInForce.DAY,
            client_order_id=f"tr-{symbol}-s-{day}"[:48],
            position_intent=PositionIntent.SELL_TO_CLOSE,
        )
        _market_order(
            state, broker, positions, orders, stopped, request,
            "trend", symbol, f"sell {qty} shares", reason,
        )


def place_daily_buys(state, broker, positions, orders, by_symbol, fractionable, equity, day, stopped):
    book = dca_book_cost(orders)
    dca_cap = DCA_FRACTION * equity
    dca_room = dca_cap - book
    state.add(f"Daily-buy book: ${book:,.2f} of ${dca_cap:,.2f} ({DCA_FRACTION:.0%} of equity).")
    if daily_buys_already_ran(orders, day):
        state.add("Daily buys: skipped, this bot already has a filled or open daily buy today.")
        return
    if dca_room < 1:
        state.add("Daily buys: skipped, the sleeve has reached 5% of equity.")
        return
    spend = min(DCA_DAILY_DOLLARS, dca_room)
    missing = []
    blocked = []
    for symbol in WATCHLIST:
        if symbol not in fractionable:
            blocked.append(symbol)
            continue
        numbers = _row_numbers(by_symbol.get(symbol))
        if None in (numbers["close"], numbers["sma5"], numbers["sma20"], numbers["momentum_20d"]):
            missing.append(symbol)
    if blocked and fractionable:
        state.add("Daily buys: skipped non-fractionable names: " + ", ".join(blocked) + ".")
    elif blocked:
        state.add("Daily buys: no fractionable symbols confirmed, so new buys are skipped.")
    if missing:
        state.add("Daily buys: skipped names without price history: " + ", ".join(missing) + ".")
    ranked = rank_uptrends(by_symbol, fractionable)
    plan, kind = daily_buy_plan(ranked, spend, FALLBACK_SYMBOL in fractionable)
    if not plan:
        state.add("Daily buys: skipped, no uptrend qualified and SPY is not fractionable.")
        return
    if kind == "fallback":
        state.add(f"Daily buys: no qualifying uptrend; buying {FALLBACK_SYMBOL} with ${spend:,.2f}.")
    else:
        detail = ", ".join(f"{symbol} ${amount:,.2f}" for symbol, amount in plan)
        state.add(f"Daily buys: {detail}.")
    for symbol, amount in plan:
        if amount < 1:
            state.add(f"{symbol} daily buy: skipped, less than $1 left in the sleeve.")
            continue
        request = MarketOrderRequest(
            symbol=symbol,
            notional=round(amount, 2),
            side=OrderSide.BUY,
            time_in_force=TimeInForce.DAY,
            client_order_id=f"dca-{symbol}-{day}"[:48],
        )
        _market_order(
            state, broker, positions, orders, stopped, request,
            "daily-buy", symbol, f"buy ${amount:,.2f} notional", "daily buy",
        )


def run_trading():
    state = RunState()
    today = datetime.now(ET).date()
    day = today.strftime("%Y%m%d")
    stopped = kill_switch_reason()
    rows = load_scan()
    by_symbol = row_by_symbol(rows)
    state.add(
        "Kill switch: "
        + (f"stopped ({stopped}). No orders will be sent." if stopped else "trading enabled.")
    )
    creds = paper_credentials()
    if creds is None:
        state.add(
            "Skipped: ALPACA_API_KEY_ID or ALPACA_API_SECRET_KEY is not set. No orders were sent."
        )
        return state
    try:
        broker = PaperBroker(*creds)
        data_client = PaperOptionDataClient(*creds)
        account = broker.get_account()
        positions = list(broker.get_all_positions() or [])
        history = list(
            broker.get_orders(
                GetOrdersRequest(
                    status=QueryOrderStatus.ALL,
                    limit=500,
                    after=datetime.now(timezone.utc) - timedelta(days=120),
                    direction=Sort.DESC,
                )
            )
            or []
        )
        today_start = datetime.now(ET).replace(hour=0, minute=0, second=0, microsecond=0)
        todays = list(
            broker.get_orders(
                GetOrdersRequest(
                    status=QueryOrderStatus.ALL,
                    limit=100,
                    after=today_start,
                    direction=Sort.DESC,
                )
            )
            or []
        )
        merged = {}
        for order in history + todays:
            key = str(getattr(order, "id", "") or order_client_id(order))
            merged[key] = order
        orders = list(merged.values())
    except Exception as exc:
        state.add(f"Skipped: could not read the paper account ({public_error(exc)}). No orders were sent.")
        return state

    try:
        clock = broker.get_clock()
        if getattr(clock, "is_open", False):
            state.add("Market: open.")
        else:
            state.add(
                "Market: closed. Day orders may queue for the next session or be rejected; either result is logged."
            )
    except Exception as exc:
        state.add(f"Market clock unavailable ({public_error(exc)}). Orders will still be attempted.")

    equity = float(getattr(account, "equity", 0) or 0)
    state.add(f"Equity used for sizing: ${equity:,.2f}.")
    if equity <= 0:
        state.add("Skipped: account equity was missing, so no orders were sent.")
        return state
    held_options = option_symbols_by_underlying(positions)
    risk_remaining = max(0.0, OPTIONS_RISK_FRACTION * equity - options_risk(positions))
    state.add(
        "Options risk budget remaining: "
        f"${risk_remaining:,.2f} of ${OPTIONS_RISK_FRACTION * equity:,.2f} "
        f"({OPTIONS_RISK_FRACTION:.0%} of equity)."
    )

    place_exits(state, broker, data_client, positions, orders, today, day, stopped)

    level = _options_level(account)
    if level is not None and level < 2:
        state.options_blocked = (
            f"options approval level is {level}; long calls and puts need level 2 or higher"
        )
        state.add(
            f"New option buys skipped: {state.options_blocked}. Exits already ran. "
            "Trend and daily buys still run."
        )
    else:
        ideas = []
        for symbol in WATCHLIST:
            row = by_symbol.get(symbol) or {}
            signal = score_signal(
                row.get("headlines"),
                _float_or_none(row.get("close")),
                _float_or_none(row.get("sma5")),
                _float_or_none(row.get("sma20")),
            )
            if signal["direction"] is None:
                state.add(f"{symbol} options: skipped, {signal['reason']}.")
                continue
            if symbol in held_options:
                state.add(f"{symbol} options: skipped, already an open option position.")
                continue
            ideas.append((symbol, row, signal))

        ranked = []
        for symbol, row, signal in ideas:
            if state.options_blocked:
                break
            spot = _float_or_none(row.get("close"))
            try:
                contracts = fetch_contracts(broker, symbol, signal["direction"], spot, today)
                if not contracts:
                    state.add(f"{symbol} options: skipped, no contract in the 14–35 day window.")
                    continue
                walk = strike_walk(spot, signal["direction"], [float(c.strike_price) for c in contracts])
                wanted = [
                    c
                    for c in contracts
                    if any(abs(float(c.strike_price) - strike) < 1e-6 for strike in walk)
                ]
                snapshots = fetch_snapshots(data_client, [c.symbol for c in wanted])
                contract_rows = _contract_rows(wanted, snapshots)
            except Exception as exc:
                message = public_error(exc)
                if _looks_like_options_permission(message):
                    state.options_blocked = message
                    state.add(
                        f"Options sleeve skipped: {message}. Trend and daily buys still run."
                    )
                    break
                state.add(f"{symbol} options: skipped, contract lookup failed ({message}).")
                continue
            atm_strike = walk[0] if walk else None
            atm_iv = None
            for contract_row in contract_rows:
                if atm_strike is not None and abs(contract_row["strike"] - atm_strike) < 1e-6:
                    atm_iv = contract_row.get("iv")
                    break
            iv_reason = iv_skip_reason(symbol, atm_iv, _float_or_none(row.get("realized_vol")))
            if iv_reason:
                state.add(f"{symbol} options: skipped, {iv_reason}.")
                continue
            choice, reason = choose_contract(spot, signal["direction"], contract_rows)
            if choice is None:
                state.add(f"{symbol} options: skipped, {reason}.")
                continue
            qty = contract_quantity(equity, choice["premium"], risk_remaining)
            if qty < 1:
                state.add(
                    f"{symbol} options: skipped, premium too high for the 2% per-trade cap."
                )
                continue
            choice = dict(choice)
            choice.update(
                {
                    "underlying": symbol,
                    "qty": qty,
                    "strength": signal["strength"],
                    "reward": reward_per_dollar(signal["strength"], choice["premium"]),
                    "signal_reason": signal["reason"],
                }
            )
            ranked.append(choice)

        ranked.sort(key=lambda item: (item["reward"], item["strength"], -item["premium"]), reverse=True)
        for index, choice in enumerate(ranked, start=1):
            symbol = choice["underlying"]
            if not state.room():
                state.add(
                    f"{symbol} options: skipped, order cap ({MAX_ORDERS_PER_RUN}) reached "
                    f"(ranked {index} by reward per premium dollar)."
                )
                continue
            if choice["premium"] * choice["qty"] > risk_remaining + 1e-6:
                qty = contract_quantity(equity, choice["premium"], risk_remaining)
                if qty < 1:
                    state.add(f"{symbol} options: skipped, options risk budget is full.")
                    continue
                choice["qty"] = qty
            client_order_id = f"opt-{symbol}-{day}"[:48]
            if blocking_order(orders, client_order_id):
                state.add(f"{symbol} options: skipped, an order with this id already exists today.")
                continue
            if stopped:
                state.add(
                    f"{symbol} options: would buy {choice['qty']} {choice['symbol']} "
                    f"limit ${choice['limit']:.2f}. Not sent because the kill switch is on. "
                    f"{choice['signal_reason']}."
                )
                continue
            request = LimitOrderRequest(
                symbol=choice["symbol"],
                qty=choice["qty"],
                side=OrderSide.BUY,
                time_in_force=TimeInForce.DAY,
                limit_price=choice["limit"],
                client_order_id=client_order_id,
                position_intent=PositionIntent.BUY_TO_OPEN,
            )
            try:
                order = submit_order(broker, request, positions)
            except Exception as exc:
                message = public_error(exc)
                if _looks_like_options_permission(message):
                    state.options_blocked = message
                    state.add(
                        f"Options sleeve stopped: {message}. Trend and daily buys still run."
                    )
                    break
                state.add(f"{symbol} options: skipped, order rejected ({message}).")
                continue
            risk_remaining -= choice["premium"] * choice["qty"]
            status = plain_value(getattr(order, "status", "")) or "submitted"
            detail = (
                f"buy {choice['qty']} {choice['symbol']} limit ${choice['limit']:.2f} "
                f"(${choice['premium'] * choice['qty']:,.2f})"
            )
            state.record_order("options", symbol, detail, status, choice["signal_reason"])
            state.add(
                f"{symbol} options: placed {detail}, status {status}. "
                f"{choice['signal_reason']}. Reward per premium dollar {choice['reward']:.3f}."
            )

    try:
        fractionable = load_fractionable(broker, WATCHLIST)
    except Exception as exc:
        fractionable = set()
        state.add(
            "Fractionable-asset check failed "
            f"({public_error(exc)}). New stock buys are skipped."
        )
    place_trend_sleeve(
        state, broker, positions, orders, by_symbol, fractionable, equity, day, stopped,
    )
    place_daily_buys(
        state, broker, positions, orders, by_symbol, fractionable, equity, day, stopped,
    )
    return state


def render(state):
    lines = [
        "## Trades today",
        "",
        f"Orders placed this run: {state.placed} of {MAX_ORDERS_PER_RUN}.",
        "Paper only (`https://paper-api.alpaca.markets`). No live orders.",
        "",
        "### Orders placed",
        "",
    ]
    if not state.orders:
        lines.append("No orders were placed.")
    else:
        lines.append("| Sleeve | Symbol | Order | Status | Reason |")
        lines.append("| --- | --- | --- | --- | --- |")
        for order in state.orders:
            reason = str(order["reason"]).replace("|", "\\|")
            lines.append(
                f"| {order['sleeve']} | {order['symbol']} | {order['detail']} | {order['status']} | {reason} |"
            )
    lines.append("")
    lines.append("### Decisions")
    lines.append("")
    if not state.decisions:
        lines.append("- No decisions.")
    else:
        for decision in state.decisions:
            lines.append(f"- {decision}")
    lines.append("")
    return _redact("\n".join(lines))


def main():
    from option_shortlist import private_output_allowed

    try:
        section = render(run_trading())
    except Exception as exc:
        section = _redact(
            "\n".join(
                [
                    "## Trades today",
                    "",
                    f"Skipped: the paper trader hit {type(exc).__name__} before it could finish. "
                    "No further orders were sent.",
                    "",
                ]
            )
        )
    if not private_output_allowed():
        print("Paper trader finished. Account, order and quote details are omitted from public runs.")
        return 0
    print(section)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as handle:
            handle.write("\n" + section)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
