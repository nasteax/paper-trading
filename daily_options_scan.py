import json
import os
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

import requests
import yfinance as yf

from config import WATCHLIST
from option_shortlist import private_output_allowed, shortlist_section

SCAN_PATH = "scan_results.json"
_ORIGINAL_REQUEST = requests.sessions.Session.request


def _cap_requests(timeout):
    def capped(self, method, url, **kwargs):
        kwargs.setdefault("timeout", timeout)
        return _ORIGINAL_REQUEST(self, method, url, **kwargs)

    requests.sessions.Session.request = capped


def _restore_requests():
    requests.sessions.Session.request = _ORIGINAL_REQUEST


def get_top_headlines(ticker_obj, limit=3):
    headlines = []
    try:
        raw_news = ticker_obj.news or []
    except Exception:
        return headlines
    for item in raw_news:
        if not isinstance(item, dict):
            continue
        content = item.get("content") if isinstance(item.get("content"), dict) else item
        title = content.get("title") or item.get("title")
        link = (
            (content.get("canonicalUrl") or {}).get("url")
            or (content.get("clickThroughUrl") or {}).get("url")
            or item.get("link")
        )
        if title:
            headlines.append((str(title).strip(), link))
        if len(headlines) >= limit:
            break
    return headlines


def close_series(frame, symbol):
    if frame is None or getattr(frame, "empty", True):
        return None
    columns = frame.columns
    if not hasattr(columns, "get_level_values"):
        if "Close" not in frame.columns:
            return None
        return frame["Close"].dropna()
    level0 = set(map(str, columns.get_level_values(0)))
    if symbol in level0 and "Close" in frame[symbol].columns:
        return frame[symbol]["Close"].dropna()
    if "Close" in level0 and symbol in frame["Close"].columns:
        return frame["Close"][symbol].dropna()
    return None


def summarize_price(series):
    if series is None:
        return None
    closes = series.dropna()
    if closes.empty:
        return None
    last_close = float(closes.iloc[-1])
    pct_change = None
    if len(closes) >= 2 and float(closes.iloc[-2]) != 0:
        prev_close = float(closes.iloc[-2])
        pct_change = ((last_close - prev_close) / prev_close) * 100.0
    sma5 = float(closes.tail(5).mean()) if len(closes) >= 5 else None
    sma20 = float(closes.tail(20).mean()) if len(closes) >= 20 else None
    realized = None
    returns = closes.pct_change().dropna().tail(20)
    if len(returns) >= 10:
        realized = float(returns.std() * (252 ** 0.5))
    momentum_20d = None
    if len(closes) >= 21 and float(closes.iloc[-21]) != 0:
        momentum_20d = (last_close / float(closes.iloc[-21])) - 1.0
    return {
        "close": last_close,
        "pct_change": pct_change,
        "sma5": sma5,
        "sma20": sma20,
        "realized_vol": realized,
        "momentum_20d": momentum_20d,
    }


PRICE_RETRY_BACKOFF_SECONDS = 0.5


def configure_yf_cache():
    """One writable timezone cache per process so threaded readers cannot lock a shared db."""
    cache_dir = tempfile.mkdtemp(prefix="yf-tz-")
    yf.set_tz_cache_location(cache_dir)
    return cache_dir


def _price_download_kwargs():
    return {
        "period": "6mo",
        "interval": "1d",
        "auto_adjust": True,
        "group_by": "ticker",
        "threads": False,
        "progress": False,
    }


def _batch_download(symbols):
    return yf.download(list(symbols), **_price_download_kwargs())


def _one_download(symbol):
    return yf.download(symbol, **_price_download_kwargs())


def _short_error(exc):
    text = f"{type(exc).__name__}: {exc}"
    return " ".join(text.split())[:200]


def download_prices(symbols, download_batch=None, download_one=None, sleep=time.sleep, log=None):
    """Download closes without yfinance's threaded timezone-cache lock.

    The batch uses threads=False. Any symbol missing from that result is
    retried alone after a short backoff. Failures are logged, not raised.
    """
    if log is None:
        def log(message):
            print(message, file=sys.stderr)

    download_batch = download_batch or _batch_download
    download_one = download_one or _one_download
    symbols = list(symbols)
    prices = {symbol: None for symbol in symbols}
    frame = None
    try:
        frame = download_batch(symbols)
    except Exception as exc:
        log(
            f"Price batch failed ({_short_error(exc)}). "
            "Retrying each symbol."
        )
    if frame is not None:
        for symbol in symbols:
            prices[symbol] = summarize_price(close_series(frame, symbol))

    missing = [symbol for symbol in symbols if not prices[symbol]]
    for symbol in missing:
        sleep(PRICE_RETRY_BACKOFF_SECONDS)
        log(f"Price retry for {symbol}: missing from the batch download.")
        try:
            one = download_one(symbol)
        except Exception as exc:
            log(f"Price retry for {symbol} failed: {_short_error(exc)}")
            continue
        prices[symbol] = summarize_price(close_series(one, symbol))
        if prices[symbol]:
            log(f"Price retry for {symbol} succeeded.")
        else:
            log(f"Price retry for {symbol} returned no closes.")
    return prices


def download_headlines(symbols):
    results = {symbol: [] for symbol in symbols}
    if not symbols:
        return results
    pool = ThreadPoolExecutor(max_workers=min(8, len(symbols)))
    futures = {
        pool.submit(get_top_headlines, yf.Ticker(symbol), 3): symbol
        for symbol in symbols
    }
    try:
        for future in as_completed(futures, timeout=120):
            symbol = futures[future]
            try:
                results[symbol] = future.result()
            except Exception:
                results[symbol] = []
    except TimeoutError:
        pass
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    return results


def build_rows(symbols, prices, headlines):
    rows = []
    for symbol in symbols:
        price = prices.get(symbol) or {}
        rows.append(
            {
                "symbol": symbol,
                "close": price.get("close"),
                "pct_change": price.get("pct_change"),
                "sma5": price.get("sma5"),
                "sma20": price.get("sma20"),
                "realized_vol": price.get("realized_vol"),
                "momentum_20d": price.get("momentum_20d"),
                "headlines": headlines.get(symbol) or [],
            }
        )
    return rows


def build_report(results):
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        f"# Daily Options Scan ({now_utc})",
        "",
        "Stock prices are downloaded in one batch. The options shortlist is read-only.",
        "",
        "| Ticker | Last Close | % Change | SMA5 | SMA20 | 20d mom | 20d RV |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in results:
        close = row["close"]
        pct = row["pct_change"]
        sma5 = row["sma5"]
        sma20 = row["sma20"]
        realized = row["realized_vol"]
        momentum = row.get("momentum_20d")
        lines.append(
            "| **{symbol}** | {close} | {pct} | {sma5} | {sma20} | {mom} | {rv} |".format(
                symbol=row["symbol"],
                close=f"${close:.2f}" if close is not None else "N/A",
                pct=f"{pct:+.2f}%" if pct is not None else "N/A",
                sma5=f"${sma5:.2f}" if sma5 is not None else "N/A",
                sma20=f"${sma20:.2f}" if sma20 is not None else "N/A",
                mom=f"{momentum * 100:+.1f}%" if momentum is not None else "N/A",
                rv=f"{realized * 100:.1f}%" if realized is not None else "N/A",
            )
        )

    lines.append("")
    lines.append("## Top 3 News Headlines")
    for row in results:
        lines.append("")
        lines.append(f"### {row['symbol']}")
        if not row["headlines"]:
            lines.append("- No recent headlines found.")
            continue
        for title, link in row["headlines"]:
            safe = str(title).replace("|", "\\|")
            if link:
                lines.append(f"- [{safe}]({link})")
            else:
                lines.append(f"- {safe}")
    lines.append("")
    return "\n".join(lines)


def write_scan_file(results):
    payload = {
        "as_of": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "symbols": [],
    }
    for row in results:
        payload["symbols"].append(
            {
                "symbol": row["symbol"],
                "close": row["close"],
                "pct_change": row["pct_change"],
                "sma5": row["sma5"],
                "sma20": row["sma20"],
                "realized_vol": row["realized_vol"],
                "momentum_20d": row.get("momentum_20d"),
                "headlines": [
                    {"title": title, "link": link} for title, link in row["headlines"]
                ],
            }
        )
    with open(SCAN_PATH, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)


def paper_section():
    try:
        from alpaca_paper import paper_account_section
    except ImportError:
        return (
            "## Paper account\n\n"
            "Skipped: the Alpaca paper account module could not be loaded. "
            "The options scan was not affected.\n"
        )
    return paper_account_section()


def main():
    configure_yf_cache()
    _cap_requests(12)
    try:
        prices = download_prices(WATCHLIST)
        headlines = download_headlines(WATCHLIST)
    finally:
        _restore_requests()
    results = build_rows(WATCHLIST, prices, headlines)
    write_scan_file(results)
    report = build_report(results).rstrip()
    if private_output_allowed():
        report += "\n\n" + shortlist_section(results) + "\n\n" + paper_section()
    else:
        report += "\n\nBroker account and indicative quotes are omitted from public runs.\n"
    print(report)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as handle:
            handle.write(report)


if __name__ == "__main__":
    main()
