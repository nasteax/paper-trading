# paper-trading

Weekday scan and paper-only trader for a configurable watchlist. Edit `WATCHLIST` in `config.py`. The scan, options sleeve, trend sleeve, and daily buys all use that list.

The options watchlist is SPY, QQQ, NVDA, AAPL, MSFT, AMZN, META, GOOGL, TSLA, AMD, AVGO, NFLX, plus liquid lower-priced names (F, SOFI, PLTR, INTC, BAC, T, PFE, NIO, RIVN, HOOD, AAL, SNAP, and others in that file). Larger names stay on the list and simply qualify less often.

## Alpaca paper account

Private workflow runs and local runs can display the Alpaca **paper** account summary. Public workflow output omits broker balances, positions, order details, and indicative quotes; this does not change the paper trader’s order rules.

Trading uses `alpaca-py` with `paper=True` and a hard-coded base URL of `https://paper-api.alpaca.markets`. Live trading hosts are refused. Option quotes are read from `https://data.alpaca.markets` and that client cannot submit orders. Credentials are the repository secrets `ALPACA_API_KEY_ID` and `ALPACA_API_SECRET_KEY`. If those secrets are missing or a read fails, the scan still finishes.

## Under-$100 options shortlist

Run `python daily_options_scan.py` locally with the existing Alpaca paper credentials in the environment, or view it in a private workflow run. The read-only shortlist screens SPY, QQQ and NVDA calls and puts 14–45 days out. It shows bid, ask, quote timestamp and worst-case entry cost at the displayed ask plus a $0.65 simulated fee. Quotes are indicative, not executable. Stale, crossed or wide quotes are excluded, and there is no order submission in the shortlist. The existing paper trader runs separately.

## Paper trader

After the scan, on weekdays during the regular session (15:30 UTC) and on manual runs, `paper_trader.py` may send paper orders:

- **Options (main):** long calls or long puts only, nearest expiry 14–35 days out, ATM or up to a few strikes OTM. A trade requires headline sentiment and price momentum to clearly agree. No trade is the normal outcome. Contracts must cost at most `MAX_PREMIUM_PER_CONTRACT` ($100), with a bid/ask spread of about 10% of mid or less ($0.05 minimum tolerance under $1) and open interest of at least 100. Up to 2% of equity per trade and 20% at risk in total, one position per symbol, sized in multiple contracts of the same option. Exits: +50%, −50%, or 5 days left.
- **Trend:** about 5% of equity in total, equal-weight across up to 10 watchlist names in an uptrend (close above the 20-day average and the 5-day average above the 20-day). Ranked by 20-day momentum. A name is sold when it drops below the 20-day average or leaves that top 10.
- **Daily buys:** $100 a day, split equally across those same uptrends and capped at 10 names so each slice is at least about $10. If none qualify, buy SPY with the $100. Names that are not fractionable or have no price history are skipped. The book still stops at 5% of equity. A second run the same day does not buy again.

Safety: set the repository variable `TRADING_ENABLED` to `false`, or commit a `TRADING_ENABLED` file containing `false`, to stop every order. At most 15 orders are sent per run. Client order ids include the date, and the trader checks existing orders and positions so a rerun the same day does not double-buy. Decisions are logged in a Trades today section. The account check itself does not place orders.
