import os
from datetime import datetime, timezone
import yfinance as yf

TICKERS = ["NVDA", "SPY", "QQQ"]


def get_atm_iv(ticker_obj, last_close):
    expirations = ticker_obj.options
    if not expirations:
        return None, None
    nearest_exp = expirations[0]
    chain = ticker_obj.option_chain(nearest_exp)
    ivs = []
    for side in (chain.calls, chain.puts):
        if side is not None and not side.empty and "strike" in side.columns and "impliedVolatility" in side.columns:
            valid = side.dropna(subset=["strike", "impliedVolatility"])
            if not valid.empty:
                idx = (valid["strike"] - last_close).abs().idxmin()
                iv = float(valid.loc[idx, "impliedVolatility"])
                if iv > 0:
                    ivs.append(iv)
    if not ivs:
        return nearest_exp, None
    return nearest_exp, (sum(ivs) / len(ivs)) * 100.0


def get_top_headlines(ticker_obj, limit=3):
    headlines = []
    raw_news = ticker_obj.news or []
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
            headlines.append((title.strip(), link))
        if len(headlines) >= limit:
            break
    return headlines


def scan_ticker(symbol):
    t = yf.Ticker(symbol)
    hist = t.history(period="5d")
    if hist.empty:
        return {
            "symbol": symbol,
            "close": None,
            "pct_change": None,
            "exp": None,
            "atm_iv": None,
            "headlines": [],
        }

    closes = hist["Close"].dropna()
    last_close = float(closes.iloc[-1])
    pct_change = None
    if len(closes) >= 2 and float(closes.iloc[-2]) != 0:
        prev_close = float(closes.iloc[-2])
        pct_change = ((last_close - prev_close) / prev_close) * 100.0

    exp, atm_iv = get_atm_iv(t, last_close)
    headlines = get_top_headlines(t, limit=3)

    return {
        "symbol": symbol,
        "close": last_close,
        "pct_change": pct_change,
        "exp": exp,
        "atm_iv": atm_iv,
        "headlines": headlines,
    }


def build_report(results):
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        f"# Daily Options Scan ({now_utc})",
        "",
        "| Ticker | Last Close | % Change | Nearest Exp | ATM IV |",
        "| --- | ---: | ---: | --- | ---: |",
    ]
    for r in results:
        close_str = f"${r['close']:.2f}" if r["close"] is not None else "N/A"
        pct_str = f"{r['pct_change']:+.2f}%" if r["pct_change"] is not None else "N/A"
        exp_str = r["exp"] or "N/A"
        iv_str = f"{r['atm_iv']:.2f}%" if r["atm_iv"] is not None else "N/A"
        lines.append(f"| **{r['symbol']}** | {close_str} | {pct_str} | {exp_str} | {iv_str} |")

    lines.append("")
    lines.append("## Top 3 News Headlines")
    for r in results:
        lines.append("")
        lines.append(f"### {r['symbol']}")
        if not r["headlines"]:
            lines.append("- No recent headlines found.")
        else:
            for title, link in r["headlines"]:
                if link:
                    lines.append(f"- [{title}]({link})")
                else:
                    lines.append(f"- {title}")

    lines.append("")
    return "\n".join(lines)


def _paper_account_section():
    try:
        from alpaca_paper import paper_account_section
    except ImportError:
        return (
            "## Paper account\n\n"
            "Skipped: the Alpaca paper account module could not be loaded. "
            "The NVDA, SPY, and QQQ scan was not affected.\n"
        )
    return paper_account_section()


def main():
    results = [scan_ticker(sym) for sym in TICKERS]
    report = build_report(results).rstrip() + "\n\n" + _paper_account_section()
    print(report)

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report)


if __name__ == "__main__":
    main()
