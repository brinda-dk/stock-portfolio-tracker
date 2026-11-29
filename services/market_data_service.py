import json
import math
import os
import time
from decimal import Decimal, InvalidOperation
from datetime import date, datetime, timedelta
from urllib.parse import quote
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError


DEFAULT_TIMEOUT_SECONDS = 8.0
DEFAULT_HISTORY_OUTPUTSIZE = 365
_CACHE = {}
_CACHE_TTL_SECONDS = 300
_QUOTE_CACHE = {}
_TIME_SERIES_CACHE = {}


class MarketDataError(Exception):
    """A safe, user-facing market-data provider error."""


def _request_timeout(timeout):
    if timeout is None:
        return DEFAULT_TIMEOUT_SECONDS
    try:
        timeout = float(timeout)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Request timeout must be a positive number.") from exc
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Request timeout must be a positive number.")
    return timeout


def normalize_provider_symbol(symbol: str) -> str:
    if not isinstance(symbol, str):
        raise ValueError("The provider returned an invalid stock symbol.")
    symbol = "".join((symbol or "").upper().split())
    if not symbol or len(symbol) > 20:
        raise ValueError("The provider returned an invalid stock symbol.")
    allowed = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.^:_/-")
    if any(character not in allowed for character in symbol):
        raise ValueError("The provider returned an invalid stock symbol.")
    return symbol


def _cache_key(query: str) -> str:
    return query.strip().lower()


def _read_cache(query: str):
    key = _cache_key(query)
    cached = _CACHE.get(key)
    if cached and cached["expires_at"] > time.monotonic():
        return cached["results"]
    if cached:
        _CACHE.pop(key, None)
    return None


def _write_cache(query: str, results):
    _CACHE[_cache_key(query)] = {
        "expires_at": time.monotonic() + _CACHE_TTL_SECONDS,
        "results": results,
    }


def search_twelve_data(query: str, api_key: str | None = None, timeout=None):
    """Search Twelve Data symbol metadata; never returns fabricated data."""
    if not isinstance(query, str):
        raise ValueError("Enter a company name or ticker symbol.")
    query = (query or "").strip()
    if not query:
        raise ValueError("Enter a company name or ticker symbol.")
    if len(query) > 100:
        raise ValueError("Search text must be 100 characters or fewer.")

    api_key = (api_key if api_key is not None else os.getenv("TWELVE_DATA_API_KEY", "")).strip()
    if not api_key:
        raise MarketDataError(
            "Stock search is not configured. Add TWELVE_DATA_API_KEY to your local .env file."
        )
    timeout = _request_timeout(timeout)

    cached = _read_cache(query)
    if cached is not None:
        return cached

    # Twelve Data's symbol_search endpoint accepts its credential as a query parameter.
    # This request is made only by the backend and the key is never returned.
    parameters = f"symbol={quote(query, safe='')}&apikey={quote(api_key, safe='')}"
    request = Request(
        f"https://api.twelvedata.com/symbol_search?{parameters}",
        headers={"Accept": "application/json"},
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        if exc.code == 429:
            raise MarketDataError("The market-data provider is rate limited. Please try again shortly.") from exc
        if exc.code in {401, 403}:
            raise MarketDataError("The market-data API key was rejected. Check TWELVE_DATA_API_KEY.") from exc
        raise MarketDataError("The market-data provider returned an error. Please try again.") from exc
    except (URLError, TimeoutError, OSError):
        raise MarketDataError("The market-data provider timed out or could not be reached. Please try again.")
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise MarketDataError("The market-data provider returned an unreadable response.")

    if not isinstance(payload, dict):
        raise MarketDataError("The market-data provider returned an unexpected response.")
    if payload.get("status") == "error":
        message = str(payload.get("message", "")).lower()
        if "apikey" in message or "api key" in message:
            raise MarketDataError("The market-data API key was rejected. Check TWELVE_DATA_API_KEY.")
        if "rate" in message or "limit" in message:
            raise MarketDataError("The market-data provider is rate limited. Please try again shortly.")
        raise MarketDataError("The market-data provider returned an error. Please try again.")

    results = []
    for item in payload.get("data", []) if isinstance(payload.get("data"), list) else []:
        if not isinstance(item, dict):
            continue
        try:
            symbol = normalize_provider_symbol(str(item.get("symbol", "")))
            company_name = str(item.get("instrument_name", "")).strip()
            exchange_name = str(item.get("exchange", "")).strip()
        except ValueError:
            continue
        if not company_name or not exchange_name:
            continue
        results.append({
            "symbol": symbol,
            "company_name": company_name[:255],
            "exchange_name": exchange_name[:100],
            "country": str(item.get("country", "")).strip()[:100],
            "currency": str(item.get("currency", "")).strip()[:20],
            "instrument_type": str(item.get("instrument_type", item.get("type", ""))).strip()[:50],
            "mic_code": str(item.get("mic_code", "")).strip()[:20],
        })

    _write_cache(query, results)
    return results


def get_twelve_data_quotes(symbols, api_key: str | None = None, timeout=None):
    """Fetch a batch quote once and reuse the existing short-lived cache."""
    if isinstance(symbols, (str, bytes)):
        raise ValueError("Supply stock symbols as a collection.")
    try:
        iterator = iter(symbols)
    except TypeError as exc:
        raise ValueError("Supply stock symbols as a collection.") from exc

    normalized = []
    seen = set()
    for symbol in iterator:
        if not isinstance(symbol, str):
            raise ValueError("A valid stock symbol is required.")
        try:
            provider_symbol = normalize_provider_symbol(symbol)
        except ValueError as exc:
            raise ValueError("A valid stock symbol is required.") from exc
        if provider_symbol not in seen:
            seen.add(provider_symbol)
            normalized.append(provider_symbol)
    if not normalized:
        return {}

    timeout = _request_timeout(timeout)
    api_key = (api_key if api_key is not None else os.getenv("TWELVE_DATA_API_KEY", "")).strip()
    if not api_key:
        return {symbol: {"status": "unavailable", "message": "Market-data provider is not configured"} for symbol in normalized}

    now = time.monotonic()
    quotes = {}
    uncached = []
    for symbol in normalized:
        cached = _QUOTE_CACHE.get(symbol)
        if cached and cached["expires_at"] > now:
            quotes[symbol] = cached["quote"]
        else:
            if cached:
                _QUOTE_CACHE.pop(symbol, None)
            uncached.append(symbol)

    if uncached:
        parameters = f"symbol={quote(','.join(uncached), safe='')}&apikey={quote(api_key, safe='')}"
        request = Request(
            f"https://api.twelvedata.com/quote?{parameters}",
            headers={"Accept": "application/json"},
        )
        try:
            with urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            if exc.code == 429:
                message = "Market-data provider rate limited"
            elif exc.code in {401, 403}:
                message = "Market-data API key was rejected"
            else:
                message = "Market-data provider error"
            payload = {"status": "error", "message": message}
        except (URLError, TimeoutError, OSError, json.JSONDecodeError, UnicodeDecodeError):
            payload = {"status": "error", "message": "Market-data provider could not be reached"}

        if isinstance(payload, dict) and payload.get("status") == "error":
            for symbol in uncached:
                quotes[symbol] = {"status": "unavailable", "message": str(payload.get("message", "Quote unavailable"))}
        elif isinstance(payload, dict):
            for symbol in uncached:
                item = payload if len(uncached) == 1 and "close" in payload else payload.get(symbol)
                if not isinstance(item, dict):
                    quotes[symbol] = {"status": "missing", "message": "No quote supplied"}
                    continue
                if item.get("status") == "error":
                    quotes[symbol] = {"status": "unavailable", "message": "Quote unavailable"}
                    continue
                try:
                    price = float(item["close"]) if item.get("close") not in (None, "") else None
                    change = float(item["change"]) if item.get("change") not in (None, "") else None
                    percent = float(item["percent_change"]) if item.get("percent_change") not in (None, "") else None
                except (KeyError, TypeError, ValueError, OverflowError):
                    price = change = percent = None
                if (
                    price is not None
                    and (not math.isfinite(price) or price <= 0)
                ) or any(
                    value is not None and not math.isfinite(value)
                    for value in (change, percent)
                ):
                    price = change = percent = None
                quote_datetime = str(item.get("datetime", "")).strip() or None
                quote_status = "available" if price is not None else "missing"
                if quote_status == "available" and quote_datetime:
                    try:
                        parsed_quote_date = (
                            datetime.fromisoformat(quote_datetime.replace("Z", "+00:00")).date()
                            if "T" in quote_datetime
                            else date.fromisoformat(quote_datetime[:10])
                        )
                        if parsed_quote_date < date.today() - timedelta(days=7):
                            quote_status = "stale"
                            price = None
                            change = None
                            percent = None
                    except (ValueError, TypeError):
                        quote_status = "stale"
                        price = None
                        change = None
                        percent = None
                quotes[symbol] = {
                    "status": quote_status,
                    "price": price,
                    "change": change,
                    "percent_change": percent,
                    "currency": str(item.get("currency", "")).strip() or None,
                    "datetime": quote_datetime,
                    "message": None if quote_status == "available" else (
                        "Latest quote is stale" if quote_status == "stale"
                        else "No reliable quote supplied"
                    ),
                }

        for symbol in uncached:
            _QUOTE_CACHE[symbol] = {
                "expires_at": now + _CACHE_TTL_SECONDS,
                "quote": quotes[symbol],
            }
    return quotes


def get_twelve_data_time_series(
    symbol: str,
    start_date=None,
    end_date=None,
    api_key: str | None = None,
    timeout=None,
    exchange: str | None = None,
):
    """Fetch provider OHLCV history and normalize it for the existing schema."""
    try:
        symbol = normalize_provider_symbol(symbol)
    except ValueError as exc:
        raise MarketDataError(str(exc)) from exc

    if start_date is not None and (
        not isinstance(start_date, date) or isinstance(start_date, datetime)
    ):
        raise ValueError("Start date must be a date.")
    if end_date is not None and (
        not isinstance(end_date, date) or isinstance(end_date, datetime)
    ):
        raise ValueError("End date must be a date.")
    if start_date is not None and end_date is not None and start_date > end_date:
        raise ValueError("Start date cannot be after end date.")

    timeout = _request_timeout(timeout)
    api_key = (api_key if api_key is not None else os.getenv("TWELVE_DATA_API_KEY", "")).strip()
    if not api_key:
        raise MarketDataError(
            "Historical data is not configured. Add TWELVE_DATA_API_KEY to the local .env file."
        )

    exchange = exchange.strip() if exchange else ""
    cache_key = (
        symbol,
        exchange,
        start_date.isoformat() if start_date else "",
        end_date.isoformat() if end_date else "",
    )
    cached = _TIME_SERIES_CACHE.get(cache_key)
    now = time.monotonic()
    if cached and cached["expires_at"] > now:
        return cached["rows"]

    parameters = {
        "symbol": symbol,
        "interval": "1day",
        "outputsize": str(DEFAULT_HISTORY_OUTPUTSIZE),
        "apikey": api_key,
    }
    if exchange:
        parameters["exchange"] = exchange
    if start_date:
        parameters["start_date"] = start_date.isoformat()
    if end_date:
        parameters["end_date"] = end_date.isoformat()
    encoded = "&".join(
        f"{quote(str(key), safe='')}={quote(str(value), safe='')}"
        for key, value in parameters.items()
    )
    request = Request(
        f"https://api.twelvedata.com/time_series?{encoded}",
        headers={"Accept": "application/json"},
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        error_body = exc.read().decode("utf-8", errors="replace")
        for credential in {api_key, quote(api_key, safe="")}:
            if credential:
                error_body = error_body.replace(credential, "[REDACTED]")
        print("TWELVE DATA HTTP STATUS:", exc.code, flush=True)
        print("TWELVE DATA ERROR BODY:", error_body, flush=True)
        if exc.code == 429:
            raise MarketDataError("The provider is rate limited. Please try again shortly.") from exc
        if exc.code in {401, 403}:
            raise MarketDataError("The market-data API key was rejected.") from exc
        if exc.code == 404:
            raise MarketDataError(
                "The provider does not support this symbol or instrument."
            ) from exc
        raise MarketDataError("The provider could not return historical data.") from exc
    except (URLError, TimeoutError, OSError):
        raise MarketDataError("The provider timed out or could not be reached.")
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise MarketDataError("The provider returned an unreadable response.")

    print("TWELVE DATA RAW RESPONSE:", payload, flush=True)
    if not isinstance(payload, dict):
        raise MarketDataError("The provider returned an unexpected response.")
    if payload.get("status") == "error":
        message = str(payload.get("message", "")).lower()
        code = str(payload.get("code", "")).lower()
        if code in {"429", "4290"} or any(
            word in message for word in ("rate", "limit", "quota", "credit")
        ):
            raise MarketDataError("The provider is rate limited. Please try again shortly.")
        if code in {"401", "403"} or "apikey" in message or "api key" in message:
            raise MarketDataError("The market-data API key was rejected.")
        unsupported_symbol = (
            "symbol" in message
            and any(
                word in message
                for word in ("invalid", "not found", "unsupported", "not supported")
            )
        )
        unsupported_instrument = (
            "instrument" in message
            and any(word in message for word in ("unsupported", "not supported"))
        )
        if code == "404" or unsupported_symbol or unsupported_instrument:
            raise MarketDataError(
                "The provider does not support this symbol or instrument."
            )
        raise MarketDataError("The provider could not return historical data.")

    values = payload.get("values")
    if not isinstance(values, list):
        raise MarketDataError("The provider returned no historical OHLCV observations.")
    if not values:
        raise MarketDataError(
            "The provider returned no historical observations for this symbol and date range."
        )

    rows = []
    for item in values:
        if not isinstance(item, dict):
            continue
        try:
            raw_date = str(item["datetime"]).strip()[:10]
            price_date = date.fromisoformat(raw_date)
            open_price = Decimal(str(item["open"]))
            high_price = Decimal(str(item["high"]))
            low_price = Decimal(str(item["low"]))
            close_price = Decimal(str(item["close"]))
            volume_value = Decimal(str(item.get("volume", "0")))
        except (KeyError, InvalidOperation, TypeError, ValueError):
            continue
        if start_date is not None and price_date < start_date:
            continue
        if end_date is not None and price_date > end_date:
            continue
        if (
            not volume_value.is_finite()
            or volume_value < 0
            or volume_value != volume_value.to_integral_value()
        ):
            continue
        volume = int(volume_value)
        if (
            any(
                not value.is_finite() or value < 0
                for value in (open_price, high_price, low_price, close_price)
            )
            or low_price > high_price
            or low_price > min(open_price, close_price)
            or high_price < max(open_price, close_price)
        ):
            continue
        rows.append({
            "price_date": price_date,
            "open_price": open_price,
            "high_price": high_price,
            "low_price": low_price,
            "close_price": close_price,
            "volume": volume,
        })
    if not rows:
        raise MarketDataError(
            "The provider returned no valid daily OHLCV observations for this symbol and date range."
        )
    rows.sort(key=lambda row: row["price_date"])
    _TIME_SERIES_CACHE[cache_key] = {
        "expires_at": now + _CACHE_TTL_SECONDS,
        "rows": rows,
    }
    return rows
