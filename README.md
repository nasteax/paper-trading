# paper-trading

Weekday scan and paper-only trader for a configurable watchlist. Edit `WATCHLIST` in `config.py`. Trend and daily buys stay on SPY, QQQ, and NVDA.

The options watchlist is SPY, QQQ, NVDA, AAPL, MSFT, AMZN, META, GOOGL, TSLA, AMD, AVGO, NFLX, plus liquid lower-priced names (F, SOFI, PLTR, INTC, BAC, T, PFE, NIO, RIVN, HOOD, AAL, SNAP, and others in that file). Larger names stay on the list and simply qualify less often.

## Alpaca paper account

The workflow reads the Alpaca **paper** account and adds a Paper account section to the job summary (equity, cash, buying power, status, open positions).

Trading uses `alpaca-py` with `paper=True` and a hard-coded base URL of `https://paper-api.alpaca.markets`. Live trading hosts are refused. Option quotes are read from `https://data.alpaca.markets` and that client cannot submit orders. Credentials are the repository secrets `ALPACA_API_KEY_ID` and `ALPACA_API_SECRET_KEY`. If those secrets are missing or a read fails, the scan still finishes.

## Paper trader

After the scan, on weekdays during the regular session (15:30 UTC) and on manual runs, `paper_trader.py` may send paper orders:

- **Options (main):** long calls or long puts only, nearest expiry 14–35 days out, ATM or up to a few strikes OTM. A trade requires headline sentiment and price momentum to clearly agree. No trade is the normal outcome. Contracts must cost at most `MAX_PREMIUM_PER_CONTRACT` ($100), with a bid/ask spread of about 10% of mid or less ($0.05 minimum tolerance under $1) and open interest of at least 100. Up to 2% of equity per trade and 20% at risk in total, one position per symbol, sized in multiple contracts of the same option. Exits: +50%, −50%, or 5 days left.
- **Trend:** about 5% of equity across SPY, QQQ, and NVDA. Hold shares when the close is above the 20-day average and sell that sleeve when it is below.
- **Daily buys:** about $100 a day split across SPY, QQQ, and NVDA, stopping once that book reaches 5% of equity.

Safety: set the repository variable `TRADING_ENABLED` to `false`, or commit a `TRADING_ENABLED` file containing `false`, to stop every order. At most 6 orders are sent per run. Client order ids include the date, and the trader checks existing orders and positions so a rerun the same day does not double-buy. Decisions are logged in a Trades today section. The account check itself does not place orders.
