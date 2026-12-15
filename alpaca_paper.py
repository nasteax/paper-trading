"""Alpaca access locked to the paper trading host.

PaperTradingClient is the read-only account check (GET /account and
GET /positions only). PaperBroker is the paper trader's client: the same
hard-coded paper host, plus validated orders. Live trading hosts are refused.
Option quotes are read from the market-data host and that client cannot
submit orders.
"""

import os
import re
from urllib.parse import urlparse

from alpaca.data.historical.option import OptionHistoricalDataClient
from alpaca.trading.client import TradingClient

# Hard-coded on purpose. Do not read this from the environment.
PAPER_BASE_URL = "https://paper-api.alpaca.markets"
PAPER_HOST = "paper-api.alpaca.markets"
DATA_BASE_URL = "https://data.alpaca.markets"
DATA_HOST = "data.alpaca.markets"
ALLOWED_GET_PATHS = frozenset({"/account", "/positions"})
OCC_SYMBOL = re.compile(r"^[A-Z]{1,6}\d{6}[CP]\d{8}$")
BROKER_GET = re.compile(
    r"^/(account|clock|positions|orders|assets(?:/[A-Za-z0-9.]+)?|options/contracts(?:/[A-Za-z0-9]+)?)$"
)


class LiveEndpointRefused(RuntimeError):
    """The request was not aimed at the Alpaca paper trading API."""


class OrderSubmissionRefused(RuntimeError):
    """The request was not a read of the account or open positions."""


def _skipped(reason):
    return "\n".join(
        [
            "## Paper account",
            "",
            f"Skipped: {reason} The options scan was not affected.",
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


def plain_value(value):
    if value is None:
        return ""
    if hasattr(value, "value"):
        return str(value.value).lower()
    return str(value).lower()


def is_occ_symbol(symbol):
    return bool(OCC_SYMBOL.fullmatch(str(symbol or "")))


def paper_credentials():
    api_key = (os.environ.get("ALPACA_API_KEY_ID") or "").strip()
    secret_key = (os.environ.get("ALPACA_API_SECRET_KEY") or "").strip()
    if not api_key or not secret_key:
        return None
    return api_key, secret_key


def _paper_get_path(path):
    text = str(path or "")
    if text.startswith("/v2/"):
        text = text[3:]
    return bool(BROKER_GET.fullmatch(text))


def validate_order_payload(data):
    """Reject live-style structures and anything that opens a short option."""
    if not isinstance(data, dict):
        raise OrderSubmissionRefused("Refusing an order with no payload.")
    if data.get("legs"):
        raise OrderSubmissionRefused("Refusing multi-leg orders.")
    order_class = plain_value(data.get("order_class"))
    if order_class in {"mleg", "bracket", "oto", "oco"}:
        raise OrderSubmissionRefused("Refusing multi-leg and bracket orders.")
    intent = plain_value(data.get("position_intent"))
    if intent in {"sell_to_open", "buy_to_close"}:
        raise OrderSubmissionRefused(
            "Refusing the order: short options and buy-to-close are not used."
        )
    side = plain_value(data.get("side"))
    if side not in {"buy", "sell"}:
        raise OrderSubmissionRefused("Refusing an order without a buy or sell side.")
    order_type = plain_value(data.get("type"))
    if order_type not in {"market", "limit"}:
        raise OrderSubmissionRefused("Refusing an order that is not a market or limit order.")
    symbol = str(data.get("symbol") or "")
    if not symbol:
        raise OrderSubmissionRefused("Refusing an order with no symbol.")
    client_order_id = str(data.get("client_order_id") or "")
    if client_order_id and len(client_order_id) > 48:
        raise OrderSubmissionRefused("client_order_id is longer than 48 characters.")
    if is_occ_symbol(symbol):
        if order_type != "limit":
            raise OrderSubmissionRefused("Option orders must be limit orders.")
        if side == "buy" and intent != "buy_to_open":
            raise OrderSubmissionRefused("Option buys must be buy-to-open.")
        if side == "sell" and intent != "sell_to_close":
            raise OrderSubmissionRefused("Option sells must be sell-to-close.")
        try:
            qty = float(data.get("qty") or 0)
        except (TypeError, ValueError):
            qty = 0
        if qty < 1 or not qty.is_integer():
            raise OrderSubmissionRefused(
                "Option quantity must be a whole number of contracts."
            )
        return
    if side == "sell" and intent not in {"", "sell_to_close"}:
        raise OrderSubmissionRefused("Equity sells must close a long position.")
    if side == "buy" and intent not in {"", "buy_to_open"}:
        raise OrderSubmissionRefused("Equity buys must be buy-to-open.")
    if side == "sell" and data.get("notional") not in (None, ""):
        raise OrderSubmissionRefused(
            "Equity sells must use a share quantity, not a notional amount."
        )


def _install_timeout(client):
    original_request = client._session.request

    def request_with_timeout(method, url, **kwargs):
        kwargs.setdefault("timeout", 30)
        return original_request(method, url, **kwargs)

    client._session.request = request_with_timeout


def assert_data_url(url):
    """Market data only. This host cannot accept orders."""
    parsed = urlparse(str(url).strip())
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme != "https"
        or host != DATA_HOST
        or parsed.username
        or parsed.password
        or parsed.port not in (None, 443)
    ):
        raise LiveEndpointRefused(
            "Refusing market-data request: only "
            f"{DATA_BASE_URL} is allowed."
        )


class PaperBroker(TradingClient):
    """Paper trading client. Orders are checked before they are sent."""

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
        _install_timeout(self)

    def _request(
        self,
        method,
        path,
        data=None,
        base_url=None,
        api_version=None,
    ):
        verb = str(method).upper()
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
        if verb == "GET":
            if not _paper_get_path(path):
                raise OrderSubmissionRefused(
                    "Refusing Alpaca read: that path is not used by the paper trader."
                )
        elif verb == "POST" and path == "/orders":
            validate_order_payload(data)
        else:
            raise OrderSubmissionRefused(
                "Refusing Alpaca request: only paper reads and checked orders are allowed."
            )
        return super()._request(verb, path, data, PAPER_BASE_URL, "v2")

    def _one_request(self, method, url, opts, retry):
        verb = str(method).upper()
        assert_paper_url(url)
        parsed = urlparse(url)
        if verb == "GET":
            if not _paper_get_path(parsed.path):
                raise OrderSubmissionRefused(
                    "Refusing Alpaca read: that path is not used by the paper trader."
                )
        elif verb == "POST" and parsed.path == "/v2/orders":
            validate_order_payload((opts or {}).get("json"))
        else:
            raise OrderSubmissionRefused(
                "Refusing Alpaca request: only paper reads and checked orders are allowed."
            )
        safe_opts = dict(opts)
        safe_opts["timeout"] = 30
        safe_opts["allow_redirects"] = False
        return super()._one_request(verb, url, safe_opts, retry)


class PaperOptionDataClient(OptionHistoricalDataClient):
    """Read-only option quotes. Hard-coded to the market-data host."""

    def __init__(self, api_key, secret_key):
        super().__init__(
            api_key=api_key,
            secret_key=secret_key,
            url_override=DATA_BASE_URL,
            sandbox=False,
        )
        if str(self._base_url).rstrip("/") != DATA_BASE_URL:
            raise LiveEndpointRefused(
                "Refusing market-data client: it is not pointed at "
                f"{DATA_BASE_URL}."
            )
        self._base_url = DATA_BASE_URL
        _install_timeout(self)

    def _request(
        self,
        method,
        path,
        data=None,
        base_url=None,
        api_version=None,
    ):
        if str(method).upper() != "GET":
            raise OrderSubmissionRefused(
                "Refusing market-data request: quotes are read-only."
            )
        target = str(base_url or self._base_url).rstrip("/")
        assert_data_url(target)
        text = str(path or "")
        if not text.startswith("/options"):
            raise OrderSubmissionRefused(
                "Refusing market-data request: only option data is read."
            )
        version = api_version if api_version else self._api_version
        return super()._request("GET", path, data, DATA_BASE_URL, version)

    def _one_request(self, method, url, opts, retry):
        if str(method).upper() != "GET":
            raise OrderSubmissionRefused(
                "Refusing market-data request: quotes are read-only."
            )
        assert_data_url(url)
        parsed = urlparse(url)
        if "/options" not in parsed.path:
            raise OrderSubmissionRefused(
                "Refusing market-data request: only option data is read."
            )
        safe_opts = dict(opts)
        safe_opts["timeout"] = 30
        safe_opts["allow_redirects"] = False
        return super()._one_request("GET", url, safe_opts, retry)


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
        f"(`{PAPER_BASE_URL}`). This check does not place orders.",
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
