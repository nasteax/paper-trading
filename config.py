"""Symbols and risk limits for the daily scan and the paper trader.

Edit WATCHLIST to change the scan, the options sleeve, and the stock sleeves.
Trend and daily buys use this full list. Options rules are unchanged.
"""

# Scan and options sleeve. Larger names stay on the list; the $100 premium
# cap means they qualify only when a liquid contract is actually cheap.
WATCHLIST = [
    "SPY",
    "QQQ",
    "NVDA",
    "AAPL",
    "MSFT",
    "AMZN",
    "META",
    "GOOGL",
    "TSLA",
    "AMD",
    "AVGO",
    "NFLX",
    "F",
    "SOFI",
    "PLTR",
    "INTC",
    "BAC",
    "T",
    "PFE",
    "NIO",
    "RIVN",
    "HOOD",
    "AAL",
    "SNAP",
    # Other liquid, lower-priced names where sub-$1 options are common.
    "CCL",
    "PLUG",
    "MARA",
    "RIOT",
    "WBD",
    "LCID",
    "PINS",
    "DKNG",
    "NU",
    "PBR",
    "CLF",
    "AGNC",
    "NOK",
    "SOUN",
    "SLV",
    "JBLU",
]

# Option price $1.00 with the standard 100 multiplier. Configurable.
MAX_PREMIUM_PER_CONTRACT = 100.0

OPTIONS_RISK_FRACTION = 0.20
OPTIONS_TRADE_FRACTION = 0.02
TREND_FRACTION = 0.05
DCA_DAILY_DOLLARS = 100.0
DCA_FRACTION = 0.05
# Room for option exits plus up to 10 trend orders and the daily-buy batch.
MAX_ORDERS_PER_RUN = 15
# Top uptrends held or bought on the stock side. $100 / 10 is about $10.
MAX_STOCK_NAMES = 10
DCA_MIN_SLICE = 10.0
# Used only when no watchlist name is in an uptrend today.
FALLBACK_SYMBOL = "SPY"

MIN_DTE = 14
MAX_DTE = 35
# ATM, one strike OTM, then up to three strikes further OTM.
MAX_OTM_STEPS = 4
EXIT_DTE = 5
TAKE_PROFIT = 0.50
STOP_LOSS = 0.50

MIN_ABS_DELTA = 0.25
MAX_STRIKE_DISTANCE = 0.05
MIN_OPEN_INTEREST = 100
MAX_SPREAD_FRACTION = 0.10
MIN_SPREAD_TOLERANCE = 0.05

# Both sides have to clear this. A score of 1, or momentum alone, is not a trade.
STRONG_SENTIMENT = 2
MOMENTUM_BAND = 0.005

# Used only when 20-day realized volatility is unavailable.
IV_CAP = {
    "SPY": 0.40,
    "QQQ": 0.45,
    "AAPL": 0.55,
    "MSFT": 0.50,
    "GOOGL": 0.50,
    "AMZN": 0.55,
    "META": 0.55,
    "NVDA": 0.75,
    "AVGO": 0.65,
    "NFLX": 0.60,
    "AMD": 0.80,
    "TSLA": 0.85,
}
DEFAULT_IV_CAP = 1.25
IV_TO_REALIZED_MAX = 1.8

if FALLBACK_SYMBOL not in WATCHLIST:
    raise RuntimeError("FALLBACK_SYMBOL must be part of WATCHLIST.")
