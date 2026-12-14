# paper-trading

Daily weekday scan of NVDA, SPY, and QQQ (last close, percent change, nearest-expiration ATM implied volatility, and headlines).

## Alpaca paper account

The scan also reads the owner's Alpaca **paper** account and adds a Paper account section to the GitHub Actions job summary: equity, cash, buying power, status, and open positions (symbol, quantity, market value, unrealized P/L).

The client is `alpaca-py`'s `TradingClient` with `paper=True` and a hard-coded base URL of `https://paper-api.alpaca.markets`. It refuses any live Alpaca endpoint and never places orders. Credentials are the repository secrets `ALPACA_API_KEY_ID` and `ALPACA_API_SECRET_KEY`. If those secrets are missing or the paper API call fails, that section is skipped with a note and the NVDA, SPY, and QQQ scan still runs.
