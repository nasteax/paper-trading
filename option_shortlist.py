"""Read-only indicative options watchlist for personal paper research."""
import os
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
WATCH = ("SPY", "QQQ", "NVDA")
CAP = Decimal("100.00")
FEE = Decimal("0.65")
MAX_QUOTE_AGE = timedelta(minutes=30)
OCC = re.compile(r"([A-Z]{1,6})(\d{6})([CP])(\d{8})")


def private_output_allowed(environ=None):
    env = os.environ if environ is None else environ
    return env.get("GITHUB_ACTIONS", "").lower() != "true" or (
        env.get("PAPER_REPO_PRIVATE", "").lower() == "true"
    )


def shortlist_rows(symbol, snapshots, now):
    today = now.astimezone(ET).date()
    rows = []
    for contract, snapshot in snapshots.items():
        match = OCC.fullmatch(contract)
        quote = getattr(snapshot, "latest_quote", None)
        if not match or match[1] != symbol or quote is None:
            continue
        try:
            expiry = datetime.strptime(match[2], "%y%m%d").date()
            stamp = quote.timestamp
            if stamp is None or stamp.utcoffset() is None:
                continue
            stamp = stamp.astimezone(timezone.utc)
            if not timedelta(0) <= now - stamp <= MAX_QUOTE_AGE:
                continue
            if stamp.astimezone(ET).date() != today:
                continue
            bid, ask = Decimal(str(quote.bid_price)), Decimal(str(quote.ask_price))
        except (AttributeError, TypeError, ValueError, InvalidOperation):
            continue
        if not 14 <= (expiry - today).days <= 45:
            continue
        if not bid.is_finite() or not ask.is_finite() or not 0 < bid <= ask:
            continue
        if (getattr(quote, "bid_size", 0) or 0) <= 0 or (getattr(quote, "ask_size", 0) or 0) <= 0:
            continue
        spread = (ask - bid) / ((ask + bid) / 2)
        total = ask * 100 + FEE
        if spread <= Decimal("0.10") and total <= CAP:
            rows.append((total, spread, contract, expiry, stamp, bid, ask, match[3]))
    rows.sort()
    return [row for side in ("C", "P") for row in [r for r in rows if r[-1] == side][:2]]


def shortlist_section(results):
    from alpaca.data.enums import OptionsFeed
    from alpaca.data.requests import OptionChainRequest
    from alpaca_paper import PaperOptionDataClient, paper_credentials

    lines = [
        "## Under-$100 options shortlist",
        "",
        "Alpaca indicative quotes are modified, not executable. Watchlist only, no orders.",
        "14–45 DTE, up to 10% spread, ask × 100 + $0.65 simulated fee,",
        "up to two calls and two puts per symbol. Quotes must be from today and ≤30 minutes old.",
        "",
    ]
    credentials = paper_credentials()
    if not credentials:
        return "\n".join(lines + ["Skipped: Alpaca credentials are not configured."])
    try:
        client = PaperOptionDataClient(*credentials)
    except Exception:
        return "\n".join(lines + ["Skipped: Alpaca market-data client unavailable."])
    spots = {row["symbol"]: row.get("close") for row in results}
    for symbol in WATCH:
        lines.append(f"### {symbol}")
        spot = spots.get(symbol)
        if spot is None or not 0 < spot < float("inf"):
            lines.append("Skipped: no reference price.")
            continue
        today = datetime.now(ET).date()
        try:
            snapshots = client.get_option_chain(OptionChainRequest(
                underlying_symbol=symbol, root_symbol=symbol,
                feed=OptionsFeed.INDICATIVE,
                strike_price_gte=round(spot * 0.85, 2),
                strike_price_lte=round(spot * 1.15, 2),
                expiration_date_gte=today + timedelta(days=14),
                expiration_date_lte=today + timedelta(days=45),
            )) or {}
            rows = shortlist_rows(symbol, snapshots, datetime.now(timezone.utc))
        except Exception:
            lines.append("Skipped: Alpaca returned no usable quote data.")
            continue
        if not rows:
            lines.append("No qualifying contract.")
        for total, spread, contract, expiry, stamp, bid, ask, side in rows:
            label = "call" if side == "C" else "put"
            lines.append(
                f"- `{contract}` ({label}, {expiry}): bid ${bid:.2f}, ask ${ask:.2f}, "
                f"${total:.2f} with fee, {spread:.1%} spread, quote {stamp:%Y-%m-%d %H:%M:%S UTC}."
            )
    return "\n".join(lines)
