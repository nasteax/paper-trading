"""Read-only Alpaca paper account snapshot.

The only host this module will call is the hard-coded paper trading API.
Live hosts are refused, and every request must be a GET of the account or
open positions. Nothing in this module submits an order.
"""

import os
from urllib.parse import urlparse

from alpaca.trading.client import TradingClient

# Hard-coded on purpose. Do not read this from the environment.
PAPER_BASE_URL = "https://paper-api.alpaca.markets"
PAPER_HOST = "paper-api.alpaca.markets"
ALLOWED_GET_PATHS = frozenset({"/account", "/positions"})


class LiveEndpointRefused(RuntimeError):
    """The request was not aimed at the Alpaca paper trading API."""


class OrderSubmissionRefused(RuntimeError):
    """The request was not a read of the account or open positions."""


def _skipped(reason):
    return "\n".join(
        [
            "## Paper account",
            "",
            f"Skipped: {reason} The NVDA, SPY, and QQQ scan was not affected.",
            "",
        ]
    )


def _redact(text):
    redacted = text
    for name in ("ALPACA_API_KEY_ID", "ALPACA_API_SECRET_KEY"):
        secret = os.environ.get(name) or ""
        if len(secret) >= 8:
            redacted = redacted.replace(secret, "[redacted]")
    return redacted


def assert_paper_url(url):
    """Refuse anything that is not HTTPS on the paper trading host."""
    parsed = urlparse(str(url).strip())
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme != "https"
        or host != PAPER_HOST
        or parsed.username
        or parsed.password
        or parsed.port not in (None, 443)
        or parsed.query
        or parsed.fragment
    ):
        raise LiveEndpointRefused(
            "Refusing Alpaca request: only "
            f"{PAPER_BASE_URL} is allowed."
        )


class PaperTradingClient(TradingClient):
    """Trading client locked to paper reads of account and positions."""

    def __init__(self, api_key, secret_key):
        super().__init__(
            api_key=api_key,
            secret_key=secret_key,
            paper=True,
            url_override=PAPER_BASE_URL,
        )
        resolved = str(self._base_url).rstrip("/")
        if resolved != PAPER_BASE_URL or not self._sandbox:
            raise LiveEndpointRefused(
                "Refusing Alpaca client: it is not pointed at the paper API."
            )
        if self._api_version != "v2":
            raise LiveEndpointRefused(
                "Refusing Alpaca client: expected the paper v2 API."
            )
        self._base_url = PAPER_BASE_URL

        original_request = self._session.request

        def request_with_timeout(method, url, **kwargs):
            kwargs.setdefault("timeout", 30)
            return original_request(method, url, **kwargs)

        self._session.request = request_with_timeout

    def _request(
        self,
        method,
        path,
        data=None,
        base_url=None,
        api_version=None,
    ):
        if str(method).upper() != "GET" or path not in ALLOWED_GET_PATHS:
            raise OrderSubmissionRefused(
                "Refusing Alpaca request: only account and open positions are read."
            )
        target = str(base_url or self._base_url).rstrip("/")
        assert_paper_url(target)
        if target != PAPER_BASE_URL:
            raise LiveEndpointRefused(
                "Refusing Alpaca request: only "
                f"{PAPER_BASE_URL} is allowed."
            )
        version = api_version if api_version else self._api_version
        if version != "v2":
            raise LiveEndpointRefused(
                "Refusing Alpaca request: expected the paper v2 API."
            )
        return super()._request(method, path, data, PAPER_BASE_URL, "v2")

    def _one_request(self, method, url, opts, retry):
        if str(method).upper() != "GET":
            raise OrderSubmissionRefused(
                "Refusing Alpaca request: only account and open positions are read."
            )
        assert_paper_url(url)
        parsed = urlparse(url)
        if parsed.path not in ("/v2/account", "/v2/positions"):
            raise OrderSubmissionRefused(
                "Refusing Alpaca request: only account and open positions are read."
            )
        safe_opts = dict(opts)
        safe_opts["timeout"] = 30
        safe_opts["allow_redirects"] = False
        return super()._one_request(method, url, safe_opts, retry)


def _money(value, signed=False):
    if value is None:
        return "N/A"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "N/A"
    if not signed:
        return f"${number:,.2f}"
    text = f"{number:+,.2f}"
    if text.startswith("+"):
        return "+$" + text[1:]
    if text.startswith("-"):
        return "-$" + text[1:]
    return "$" + text


def _status_text(status):
    value = getattr(status, "value", status)
    if value is None or value == "":
        return "N/A"
    return str(value)


def _qty_text(value):
    if value is None:
        return "N/A"
    text = str(value)
    try:
        number = float(text)
    except (TypeError, ValueError):
        return text
    if number.is_integer():
        return str(int(number))
    return f"{number:.8f}".rstrip("0").rstrip(".")


def _format_section(account, positions):
    lines = [
        "## Paper account",
        "",
        "Read-only snapshot from the Alpaca paper API "
        f"(`{PAPER_BASE_URL}`). No orders were placed.",
        "",
        "| Equity | Cash | Buying power | Status |",
        "| ---: | ---: | ---: | --- |",
        "| {equity} | {cash} | {buying_power} | {status} |".format(
            equity=_money(getattr(account, "equity", None)),
            cash=_money(getattr(account, "cash", None)),
            buying_power=_money(getattr(account, "buying_power", None)),
            status=_status_text(getattr(account, "status", None)),
        ),
        "",
        f"### Open positions ({len(positions)})",
        "",
    ]
    if not positions:
        lines.append("No open positions.")
    else:
        lines.append("| Symbol | Qty | Market value | Unrealized P/L |")
        lines.append("| --- | ---: | ---: | ---: |")
        ordered = sorted(positions, key=lambda pos: str(getattr(pos, "symbol", "")))
        for pos in ordered:
            lines.append(
                "| {symbol} | {qty} | {market_value} | {unrealized_pl} |".format(
                    symbol=getattr(pos, "symbol", "N/A"),
                    qty=_qty_text(getattr(pos, "qty", None)),
                    market_value=_money(getattr(pos, "market_value", None)),
                    unrealized_pl=_money(getattr(pos, "unrealized_pl", None), signed=True),
                )
            )
    lines.append("")
    return "\n".join(lines)


def _failure_note(exc):
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        return _skipped(f"the Alpaca paper API request failed (HTTP {status}).")
    if isinstance(exc, (LiveEndpointRefused, OrderSubmissionRefused)):
        return _skipped(
            "the Alpaca call was refused because it was not a read against the paper API."
        )
    return _skipped("the Alpaca paper API request failed.")


def paper_account_section():
    """Markdown for the job summary. Never raises; failures become a skip note."""
    try:
        return _redact(_build_paper_account_section())
    except Exception:
        return _redact(
            _skipped("the Alpaca paper account check failed unexpectedly.")
        )


def _build_paper_account_section():
    api_key = (os.environ.get("ALPACA_API_KEY_ID") or "").strip()
    secret_key = (os.environ.get("ALPACA_API_SECRET_KEY") or "").strip()
    if not api_key or not secret_key:
        return _skipped("ALPACA_API_KEY_ID or ALPACA_API_SECRET_KEY is not set.")

    try:
        client = PaperTradingClient(api_key, secret_key)
        account = client.get_account()
        positions = client.get_all_positions()
    except Exception as exc:
        return _failure_note(exc)

    if not isinstance(positions, list):
        return _skipped(
            "the Alpaca paper API returned an unexpected positions payload."
        )
    return _format_section(account, positions)
