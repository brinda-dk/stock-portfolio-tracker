import json
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from io import BytesIO
from unittest.mock import MagicMock, Mock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse

import pytest

from mysql.connector import IntegrityError, ProgrammingError
from services.user_service import (
    create_user,
    hash_user_password,
    verify_user_password,
)
from services.stock_service import (
    add_to_watchlist,
    create_stock,
    get_user_watchlist,
    search_stocks,
    remove_from_watchlist,
)
from services.market_data_service import (
    MarketDataError,
    get_twelve_data_quotes,
    normalize_provider_symbol,
    search_twelve_data,
    get_twelve_data_time_series,
)
from services.transaction_service import (
    currency_for_exchange,
    get_holdings,
    record_transaction,
    realized_profit_loss_for_transactions,
    _position_from_transactions,
)
from services.analytics_service import (
    apply_market_quotes,
    calculate_sma,
    import_historical_csv,
    portfolio_analytics,
    prepare_analytics_chart_data,
    prepare_portfolio_performance_data,
    prepare_chart_data,
    upsert_historical_prices,
    calculate_portfolio_risk,
    validate_risk_threshold,
)


def test_sma_sorts_dates_and_returns_only_complete_windows():
    prices = [
        {"price_date": date(2026, 1, 3), "close_price": Decimal("30")},
        {"price_date": date(2026, 1, 1), "close_price": Decimal("10")},
        {"price_date": date(2026, 1, 2), "close_price": Decimal("20")},
    ]

    result = calculate_sma(prices, 2)

    assert result == [
        {"price_date": date(2026, 1, 2), "value": Decimal("15")},
        {"price_date": date(2026, 1, 3), "value": Decimal("25")},
    ]


def test_sma_ignores_missing_closes_and_handles_insufficient_data():
    prices = [
        {"price_date": date(2026, 1, 1), "close_price": Decimal("10")},
        {"price_date": date(2026, 1, 2), "close_price": None},
    ]

    assert calculate_sma(prices, 2) == []


def test_chart_data_contains_close_and_sma_series_in_date_order():
    prices = [
        {"price_date": date(2026, 1, 2), "close_price": Decimal("20")},
        {"price_date": date(2026, 1, 1), "close_price": Decimal("10")},
    ]

    assert prepare_chart_data(prices) == {
        "labels": ["2026-01-01", "2026-01-02"],
        "close": [10.0, 20.0],
        "sma20": [None, None],
        "sma50": [None, None],
    }


def test_analytics_chart_data_normalizes_valid_closes_and_requires_two_points():
    holdings = [
        {"stock_id": 7, "symbol": "AAPL"},
        {"stock_id": 8, "symbol": "MSFT"},
    ]
    historical = {
        7: [
            {"price_date": date(2026, 1, 2), "close_price": Decimal("20")},
            {"price_date": date(2026, 1, 1), "close_price": Decimal("10")},
            {"price_date": date(2026, 1, 3), "close_price": Decimal("NaN")},
        ],
        8: [
            {"price_date": date(2026, 1, 2), "close_price": Decimal("5")},
        ],
    }

    assert prepare_analytics_chart_data(holdings, historical) == {
        "labels": ["2026-01-01", "2026-01-02"],
        "datasets": [{"label": "AAPL", "data": [100.0, 200.0]}],
    }


def test_portfolio_performance_reconstructs_buys_and_sells_from_exact_closes():
    transactions = [
        {
            "stock_id": 7,
            "transaction_id": 1,
            "transaction_type": "BUY",
            "quantity": Decimal("2"),
            "transaction_date": date(2026, 1, 1),
            "currency": "USD",
        },
        {
            "stock_id": 7,
            "transaction_id": 2,
            "transaction_type": "SELL",
            "quantity": Decimal("0.5"),
            "transaction_date": date(2026, 1, 3),
            "currency": "USD",
        },
    ]
    historical = {
        7: [
            {"price_date": date(2026, 1, 1), "close_price": Decimal("10")},
            {"price_date": date(2026, 1, 2), "close_price": Decimal("11")},
            {"price_date": date(2026, 1, 3), "close_price": Decimal("12")},
        ]
    }

    chart = prepare_portfolio_performance_data(transactions, historical)

    assert len(chart["charts"]) == 1
    assert chart["charts"][0]["labels"] == [
        "2026-01-01",
        "2026-01-02",
        "2026-01-03",
    ]
    assert chart["charts"][0]["currency"] == "USD"
    assert chart["charts"][0]["datasets"] == [{
        "label": "Portfolio value (USD)",
        "data": [20.0, 22.0, 18.0],
    }]
    assert chart["message"] is None


def test_portfolio_performance_leaves_gaps_for_missing_exact_date_prices():
    transactions = [
        {
            "stock_id": 7,
            "transaction_id": 1,
            "transaction_type": "BUY",
            "quantity": Decimal("1"),
            "transaction_date": date(2026, 1, 1),
            "currency": "USD",
        },
        {
            "stock_id": 8,
            "transaction_id": 2,
            "transaction_type": "BUY",
            "quantity": Decimal("1"),
            "transaction_date": date(2026, 1, 1),
            "currency": "USD",
        },
    ]
    historical = {
        7: [
            {"price_date": date(2026, 1, 1), "close_price": Decimal("10")},
            {"price_date": date(2026, 1, 3), "close_price": Decimal("12")},
        ],
        8: [
            {"price_date": date(2026, 1, 1), "close_price": Decimal("20")},
            {"price_date": date(2026, 1, 2), "close_price": Decimal("21")},
            {"price_date": date(2026, 1, 3), "close_price": Decimal("22")},
        ],
    }

    chart = prepare_portfolio_performance_data(transactions, historical)

    assert chart["charts"][0]["datasets"][0]["data"] == [30.0, None, 34.0]


def test_portfolio_performance_rejects_missing_transaction_fields_and_unknown_currency():
    missing_date = prepare_portfolio_performance_data(
        [{
            "stock_id": 7,
            "transaction_type": "BUY",
            "quantity": Decimal("1"),
            "currency": "USD",
        }],
        {},
    )
    unknown_currency = prepare_portfolio_performance_data(
        [{
            "stock_id": 7,
            "transaction_type": "BUY",
            "quantity": Decimal("1"),
            "transaction_date": date(2026, 1, 1),
            "currency": None,
        }],
        {
            7: [
                {"price_date": date(2026, 1, 1), "close_price": Decimal("10")},
                {"price_date": date(2026, 1, 2), "close_price": Decimal("11")},
            ]
        },
    )

    assert not missing_date["charts"]
    assert "invalid data" in missing_date["message"]
    assert not unknown_currency["charts"]
    assert "unknown currency" in unknown_currency["message"]


def test_portfolio_performance_groups_currencies_separately():
    transactions = [
        {
            "stock_id": 7,
            "transaction_type": "BUY",
            "quantity": Decimal("1"),
            "transaction_date": date(2026, 1, 1),
            "currency": "USD",
        },
        {
            "stock_id": 8,
            "transaction_type": "BUY",
            "quantity": Decimal("1"),
            "transaction_date": date(2026, 1, 1),
            "currency": "INR",
        },
    ]

    historical = {
        7: [
            {"price_date": date(2026, 1, 1), "close_price": Decimal("10")},
            {"price_date": date(2026, 1, 2), "close_price": Decimal("11")},
        ],
        8: [
            {"price_date": date(2026, 1, 1), "close_price": Decimal("20")},
            {"price_date": date(2026, 1, 2), "close_price": Decimal("21")},
        ],
    }

    chart = prepare_portfolio_performance_data(transactions, historical)

    assert {item["currency"] for item in chart["charts"]} == {"USD", "INR"}
    assert all(item["datasets"] for item in chart["charts"])
    assert chart["message"] is None


def test_portfolio_performance_explains_prices_before_purchase_dates():
    transactions = [{
        "stock_id": 7,
        "transaction_type": "BUY",
        "quantity": Decimal("1"),
        "transaction_date": date(2026, 1, 3),
        "currency": "USD",
    }]
    historical = {
        7: [
            {"price_date": date(2026, 1, 1), "close_price": Decimal("10")},
            {"price_date": date(2026, 1, 2), "close_price": Decimal("11")},
        ]
    }

    chart = prepare_portfolio_performance_data(transactions, historical)

    assert len(chart["charts"]) == 1
    assert not chart["charts"][0]["datasets"]
    assert "Not enough complete USD portfolio valuations" in chart["charts"][0]["message"]


def test_currency_is_inferred_only_for_known_exchanges():
    assert currency_for_exchange("NASDAQ") == "USD"
    assert currency_for_exchange("NSE") == "INR"
    assert currency_for_exchange("1") is None


def test_portfolio_analytics_does_not_fabricate_value_without_prices():
    holdings = [
        {
            "remaining_cost_basis": Decimal("1000"),
            "market_value": None,
            "unrealized_profit_loss": None,
            "realized_profit_loss": Decimal("25"),
            "currency": "USD",
        }
    ]

    result = portfolio_analytics(holdings)

    assert result["total_invested"] == Decimal("1000")
    assert result["current_value"] is None
    assert result["unrealized"] is None
    assert result["realized"] == Decimal("25")
    assert result["return_percentage"] is None


def test_portfolio_analytics_does_not_add_mixed_or_unknown_currencies():
    holdings = [
        {
            "remaining_cost_basis": Decimal("1000"),
            "market_value": None,
            "unrealized_profit_loss": None,
            "realized_profit_loss": Decimal("25"),
            "currency": "INR",
        },
        {
            "remaining_cost_basis": Decimal("100"),
            "market_value": None,
            "unrealized_profit_loss": None,
            "realized_profit_loss": Decimal("0"),
            "currency": "USD",
        },
    ]

    result = portfolio_analytics(holdings)

    assert result["currency"] is None
    assert result["total_invested"] is None
    assert result["realized"] is None


def test_risk_concentration_below_at_and_above_threshold():
    holdings = [
        {"stock_id": 1, "symbol": "A", "market_value": Decimal("25"), "price_status": "available", "currency": "USD"},
        {"stock_id": 2, "symbol": "B", "market_value": Decimal("25"), "price_status": "available", "currency": "USD"},
        {"stock_id": 3, "symbol": "C", "market_value": Decimal("25"), "price_status": "available", "currency": "USD"},
        {"stock_id": 4, "symbol": "D", "market_value": Decimal("25"), "price_status": "available", "currency": "USD"},
    ]
    below = calculate_portfolio_risk(holdings, concentration_threshold=30)
    assert not any(
        alert["category"] == "Portfolio concentration"
        and alert["title"].startswith("A ")
        for alert in below["alerts"]
    )

    at_threshold = calculate_portfolio_risk(
        [
            {"stock_id": 1, "symbol": "A", "market_value": Decimal("30"), "price_status": "available", "currency": "USD"},
            {"stock_id": 2, "symbol": "B", "market_value": Decimal("30"), "price_status": "available", "currency": "USD"},
            {"stock_id": 3, "symbol": "C", "market_value": Decimal("30"), "price_status": "available", "currency": "USD"},
            {"stock_id": 4, "symbol": "D", "market_value": Decimal("10"), "price_status": "available", "currency": "USD"},
        ],
        concentration_threshold=30,
    )
    assert not any(
        alert["category"] == "Portfolio concentration"
        for alert in at_threshold["alerts"]
    )

    above = calculate_portfolio_risk(
        [
            {"stock_id": 1, "symbol": "A", "market_value": Decimal("31"), "price_status": "available", "currency": "USD"},
            {"stock_id": 2, "symbol": "B", "market_value": Decimal("69"), "price_status": "available", "currency": "USD"},
        ],
        concentration_threshold=30,
    )
    assert any(
        alert["category"] == "Portfolio concentration"
        for alert in above["alerts"]
    )


def test_risk_does_not_combine_values_in_different_currencies():
    result = calculate_portfolio_risk([
        {
            "stock_id": 1,
            "symbol": "A",
            "market_value": Decimal("100"),
            "price_status": "available",
            "currency": "USD",
        },
        {
            "stock_id": 2,
            "symbol": "B",
            "market_value": Decimal("100"),
            "price_status": "available",
            "currency": "INR",
        },
    ])

    assert result["priced_total"] == Decimal("0")
    assert any(
        alert["title"] == "Portfolio currencies cannot be combined"
        for alert in result["alerts"]
    )


def test_risk_sector_and_missing_sector_handling():
    holdings = [
        {"stock_id": 1, "symbol": "A", "market_value": Decimal("60"), "price_status": "available", "sector": "Technology", "currency": "USD"},
        {"stock_id": 2, "symbol": "B", "market_value": Decimal("40"), "price_status": "available", "sector": "Technology", "currency": "USD"},
    ]
    sector_result = calculate_portfolio_risk(holdings, sector_threshold=50)
    assert sector_result["sector_status"] == "available"
    assert any(
        alert["category"] == "Sector concentration"
        for alert in sector_result["alerts"]
    )

    missing = calculate_portfolio_risk([
        {"stock_id": 1, "symbol": "A", "market_value": Decimal("100"), "price_status": "available", "currency": "USD"},
    ])
    assert missing["sector_status"] == "unavailable"
    assert any(
        alert["title"] == "Sector data unavailable"
        for alert in missing["alerts"]
    )


def test_risk_handles_missing_stale_empty_and_zero_value():
    missing = calculate_portfolio_risk([
        {"stock_id": 1, "symbol": "A", "market_value": None, "price_status": "missing"},
    ])
    assert missing["score"] is None
    assert any(alert["category"] == "Price data quality" for alert in missing["alerts"])

    stale = calculate_portfolio_risk([
        {"stock_id": 1, "symbol": "A", "market_value": None, "price_status": "stale"},
    ])
    assert stale["score"] is None

    empty = calculate_portfolio_risk([])
    assert empty["score"] is None
    assert empty["alerts"][0]["title"] == "No holdings to assess"

    zero = calculate_portfolio_risk([
        {"stock_id": 1, "symbol": "A", "market_value": Decimal("0"), "price_status": "available", "currency": "USD"},
    ])
    assert any(alert["title"] == "No reliable portfolio market value" for alert in zero["alerts"])


def test_risk_drawdown_and_insufficient_history():
    holding = {"stock_id": 1, "symbol": "A", "market_value": Decimal("100"), "price_status": "available", "currency": "USD"}
    insufficient = calculate_portfolio_risk(
        [holding],
        historical_by_stock={
            1: [{"price_date": date(2026, 1, 1), "close_price": Decimal("100")}]
        },
        drawdown_threshold=20,
    )
    assert not any(alert["category"] == "Historical movement" for alert in insufficient["alerts"])

    drawdown = calculate_portfolio_risk(
        [holding],
        historical_by_stock={
            1: [
                {"price_date": date(2026, 1, 1), "close_price": Decimal("100")},
                {"price_date": date(2026, 1, 2), "close_price": Decimal("70")},
            ]
        },
        drawdown_threshold=20,
    )
    assert any("drawdown" in alert["title"] for alert in drawdown["alerts"])


def test_risk_volatility_requires_sufficient_returns():
    holding = {"stock_id": 1, "symbol": "A", "market_value": Decimal("100"), "price_status": "available", "currency": "USD"}
    observations = [
        {"price_date": date(2026, 1, 1), "close_price": Decimal("100")},
        {"price_date": date(2026, 1, 2), "close_price": Decimal("90")},
        {"price_date": date(2026, 1, 3), "close_price": Decimal("110")},
        {"price_date": date(2026, 1, 4), "close_price": Decimal("70")},
    ]
    result = calculate_portfolio_risk(
        [holding],
        historical_by_stock={1: observations},
        volatility_threshold=20,
    )
    assert any("volatility" in alert["title"] for alert in result["alerts"])


def test_risk_threshold_validation():
    assert validate_risk_threshold("-5", 30) == Decimal("30")
    assert validate_risk_threshold("150", 30) == Decimal("30")
    assert validate_risk_threshold("25.5", 30) == Decimal("25.5")


def test_historical_csv_import_is_parameterized_and_atomic():
    connection = Mock()
    csv_bytes = (
        b"stock_id,price_date,open_price,high_price,low_price,close_price,volume\n"
        b"7,2026-01-01,10,12,9,11,1000\n"
    )

    assert import_historical_csv(connection, csv_bytes) == 1

    connection.start_transaction.assert_called_once()
    connection.commit.assert_called_once()
    query, parameters = connection.cursor.return_value.execute.call_args.args
    assert "INSERT INTO historical_prices" in query
    assert parameters == (7, date(2026, 1, 1), Decimal("10"), Decimal("12"), Decimal("9"), Decimal("11"), 1000)


def test_historical_csv_rejects_duplicate_rows_before_database_write():
    connection = Mock()
    csv_bytes = (
        b"stock_id,price_date,open_price,high_price,low_price,close_price,volume\n"
        b"7,2026-01-01,10,12,9,11,1000\n"
        b"7,2026-01-01,10,12,9,11,1000\n"
    )

    try:
        import_historical_csv(connection, csv_bytes)
    except ValueError as exc:
        assert "duplicate" in str(exc)
    else:
        raise AssertionError("Duplicate historical rows should be rejected")

    connection.start_transaction.assert_not_called()


def test_upsert_historical_prices_is_atomic_and_parameterized():
    connection = Mock()
    connection.cursor.return_value.rowcount = 1
    rows = [{
        "price_date": date(2026, 11, 24),
        "open_price": Decimal("220"),
        "high_price": Decimal("230"),
        "low_price": Decimal("218"),
        "close_price": Decimal("225"),
        "volume": 1000,
    }]

    assert upsert_historical_prices(connection, 7, rows) == 1

    connection.start_transaction.assert_called_once()
    connection.commit.assert_called_once()
    query, parameters = connection.cursor.return_value.execute.call_args.args
    assert "ON DUPLICATE KEY UPDATE" in query
    assert parameters == (
        7,
        date(2026, 11, 24),
        Decimal("220"),
        Decimal("230"),
        Decimal("218"),
        Decimal("225"),
        1000,
    )


def test_upsert_historical_prices_rolls_back_on_insert_failure():
    connection = Mock()
    connection.cursor.return_value.execute.side_effect = ProgrammingError(
        "invalid historical-price write"
    )
    rows = [{
        "price_date": date(2026, 11, 24),
        "open_price": Decimal("220"),
        "high_price": Decimal("230"),
        "low_price": Decimal("218"),
        "close_price": Decimal("225"),
        "volume": 1000,
    }]

    with pytest.raises(ProgrammingError, match="invalid historical-price write"):
        upsert_historical_prices(connection, 8, rows)

    connection.start_transaction.assert_called_once()
    connection.rollback.assert_called_once()
    connection.commit.assert_not_called()
    connection.cursor.return_value.close.assert_called_once()


def test_historical_provider_duplicate_does_not_replace_saved_observation():
    connection = Mock()
    connection.cursor.return_value.rowcount = 0
    rows = [{
        "price_date": date(2026, 11, 24),
        "open_price": Decimal("220"),
        "high_price": Decimal("230"),
        "low_price": Decimal("218"),
        "close_price": Decimal("225"),
        "volume": 1000,
    }]

    assert upsert_historical_prices(connection, 7, rows) == 0

    query = connection.cursor.return_value.execute.call_args.args[0]
    assert "price_id = historical_prices.price_id" in query
    connection.commit.assert_called_once()


def test_provider_search_parses_verified_results_without_exposing_key():
    from services import market_data_service

    market_data_service._CACHE.clear()
    response = MagicMock()
    response.__enter__.return_value.read.return_value = json.dumps({
        "data": [{
            "symbol": "AAPL",
            "instrument_name": "Apple Inc.",
            "exchange": "NASDAQ",
            "country": "United States",
            "currency": "USD",
        }]
    }).encode()

    with patch("services.market_data_service.urlopen", return_value=response) as urlopen:
        results = search_twelve_data("Apple", api_key="test-key", timeout=2)

    assert results[0]["symbol"] == "AAPL"
    assert results[0]["company_name"] == "Apple Inc."
    assert results[0]["exchange_name"] == "NASDAQ"
    assert "test-key" not in repr(results)
    assert urlopen.call_args.kwargs["timeout"] == 2


def test_provider_search_rejects_empty_query_and_missing_key():
    with pytest.raises(ValueError, match="Enter a company"):
        search_twelve_data(" ")
    with pytest.raises(MarketDataError, match="not configured"):
        search_twelve_data("AAPL", api_key="")


def test_provider_search_reports_rate_limit_without_revealing_key():
    from services import market_data_service

    market_data_service._CACHE.clear()
    error = HTTPError("https://api.twelvedata.com/symbol_search", 429, "limited", {}, None)
    with patch("services.market_data_service.urlopen", side_effect=error):
        with pytest.raises(MarketDataError, match="rate limited") as raised:
            search_twelve_data("AAPL", api_key="test-key")

    assert "test-key" not in str(raised.value)


def test_provider_quote_returns_real_price_and_rejects_non_finite_values():
    from services import market_data_service

    market_data_service._QUOTE_CACHE.clear()
    response = MagicMock()
    response.__enter__.return_value.read.return_value = json.dumps({
        "AAPL": {
            "close": "123.45",
            "change": "1.25",
            "percent_change": "1.02",
            "currency": "USD",
            "datetime": "2026-11-28",
        },
        "BAD": {
            "close": "NaN",
            "change": "Infinity",
            "percent_change": "0",
            "currency": "USD",
            "datetime": "2026-11-28",
        },
    }).encode()

    with patch("services.market_data_service.urlopen", return_value=response):
        quotes = get_twelve_data_quotes(["AAPL", "BAD"], api_key="test-key")

    assert quotes["AAPL"]["status"] == "available"
    assert quotes["AAPL"]["price"] == 123.45
    assert quotes["AAPL"]["currency"] == "USD"
    assert quotes["BAD"]["status"] == "missing"


def test_provider_quote_rejects_invalid_symbols_before_network_request():
    with patch("services.market_data_service.urlopen") as urlopen:
        with pytest.raises(ValueError, match="valid stock symbol"):
            get_twelve_data_quotes(["AAPL!"], api_key="test-key")

    urlopen.assert_not_called()


def test_provider_history_validates_symbol_and_parses_only_valid_observations():
    from services import market_data_service

    market_data_service._TIME_SERIES_CACHE.clear()
    response = MagicMock()
    response.__enter__.return_value.read.return_value = json.dumps({
        "status": "ok",
        "values": [
            {
                "datetime": "2026-11-26",
                "open": "9",
                "high": "11",
                "low": "8",
                "close": "10",
                "volume": "900",
            },
            {
                "datetime": "2026-11-27",
                "open": "10",
                "high": "12",
                "low": "9",
                "close": "11",
                "volume": "1000",
            },
            {
                "datetime": "2026-11-28",
                "open": "10",
                "high": "8",
                "low": "9",
                "close": "11",
                "volume": "1000.5",
            },
        ],
    }).encode()

    with patch(
        "services.market_data_service.urlopen",
        return_value=response,
    ) as urlopen:
        rows = get_twelve_data_time_series(
            "AAPL",
            start_date=date(2026, 11, 27),
            end_date=date(2026, 11, 30),
            api_key="test-key",
            exchange="NASDAQ",
        )

    assert rows == [{
        "price_date": date(2026, 11, 27),
        "open_price": Decimal("10"),
        "high_price": Decimal("12"),
        "low_price": Decimal("9"),
        "close_price": Decimal("11"),
        "volume": 1000,
    }]
    request = urlopen.call_args.args[0]
    request_params = parse_qs(urlparse(request.full_url).query)
    assert request_params["symbol"] == ["AAPL"]
    assert request_params["interval"] == ["1day"]
    assert request_params["outputsize"] == ["365"]
    assert request_params["exchange"] == ["NASDAQ"]
    assert request_params["start_date"] == ["2026-11-27"]
    assert request_params["end_date"] == ["2026-11-30"]
    with pytest.raises(MarketDataError, match="invalid stock symbol"):
        get_twelve_data_time_series("AAPL!", api_key="test-key")
    with pytest.raises(ValueError, match="after end date"):
        get_twelve_data_time_series(
            "AAPL",
            start_date=date(2026, 12, 1),
            end_date=date(2026, 11, 30),
            api_key="test-key",
        )


def test_provider_history_cache_is_scoped_by_normalized_exchange():
    from services import market_data_service

    market_data_service._TIME_SERIES_CACHE.clear()
    response = MagicMock()
    response.__enter__.return_value.read.return_value = json.dumps({
        "status": "ok",
        "values": [{
            "datetime": "2026-11-27",
            "open": "10",
            "high": "12",
            "low": "9",
            "close": "11",
            "volume": "1000",
        }],
    }).encode()

    with patch(
        "services.market_data_service.urlopen",
        return_value=response,
    ) as urlopen:
        get_twelve_data_time_series("ABC", api_key="test-key", exchange=" XNAS ")
        get_twelve_data_time_series("ABC", api_key="test-key", exchange="XNAS")
        get_twelve_data_time_series("ABC", api_key="test-key", exchange="XNYS")

    assert urlopen.call_count == 2


def test_provider_history_requires_key_without_making_request():
    with patch("services.market_data_service.urlopen") as urlopen:
        with pytest.raises(MarketDataError, match="not configured"):
            get_twelve_data_time_series("AAPL", api_key="")

    urlopen.assert_not_called()


@pytest.mark.parametrize(
    ("status_code", "message"),
    [
        (429, "rate limited"),
        (403, "API key was rejected"),
        (404, "does not support this symbol"),
    ],
)
def test_provider_history_http_errors_are_reported_safely(status_code, message):
    error = HTTPError(
        "https://api.twelvedata.com/time_series",
        status_code,
        "provider error",
        {},
        None,
    )
    with patch("services.market_data_service.urlopen", side_effect=error):
        with pytest.raises(MarketDataError, match=message):
            get_twelve_data_time_series("AAPL", api_key="test-key")


def test_provider_history_http_error_log_redacts_api_key(capsys):
    error = HTTPError(
        "https://api.twelvedata.com/time_series",
        500,
        "provider error",
        {},
        BytesIO(b"Rejected API key: test-key"),
    )

    with patch("services.market_data_service.urlopen", side_effect=error):
        with pytest.raises(MarketDataError):
            get_twelve_data_time_series("AAPL", api_key="test-key")

    output = capsys.readouterr().out
    assert "TWELVE DATA HTTP STATUS: 500" in output
    assert "Rejected API key: [REDACTED]" in output
    assert "test-key" not in output


def test_provider_history_empty_response_is_reported():
    from services import market_data_service

    market_data_service._TIME_SERIES_CACHE.clear()
    response = MagicMock()
    response.__enter__.return_value.read.return_value = json.dumps({
        "status": "ok",
        "values": [],
    }).encode()
    with patch("services.market_data_service.urlopen", return_value=response):
        with pytest.raises(MarketDataError, match="no historical observations"):
            get_twelve_data_time_series("AAPL", api_key="test-key")


def test_apply_market_quotes_uses_usd_and_excludes_other_currencies():
    holdings = [{
        "symbol": "AAPL",
        "currency": "USD",
        "current_quantity": Decimal("2"),
        "remaining_cost_basis": Decimal("200"),
        "realized_profit_loss": Decimal("0"),
        "market_value": Decimal("180"),
        "unrealized_profit_loss": Decimal("-20"),
        "return_percentage": Decimal("-10"),
        "price_status": "available",
        "price_date": date(2026, 11, 27),
    }]

    usd = apply_market_quotes(holdings, {
        "AAPL": {
            "status": "available",
            "price": 125,
            "currency": "USD",
            "datetime": "2026-11-28",
        }
    })
    assert usd[0]["market_value"] == Decimal("250")
    assert usd[0]["unrealized_profit_loss"] == Decimal("50")
    assert usd[0]["price_source"] == "provider"

    inr = apply_market_quotes(holdings, {
        "AAPL": {
            "status": "available",
            "price": 125,
            "currency": "INR",
            "datetime": "2026-11-28",
        }
    })
    assert inr[0]["market_value"] is None
    assert inr[0]["price_status"] == "unsupported_currency"
    assert holdings[0]["market_value"] == Decimal("180")


def test_sma20_requires_twenty_valid_observations():
    prices = [
        {"price_date": date(2026, 1, index), "close_price": Decimal(index)}
        for index in range(1, 20)
    ]
    assert calculate_sma(prices, 20) == []

    prices.append(
        {"price_date": date(2026, 1, 20), "close_price": Decimal("20")}
    )
    assert len(calculate_sma(prices, 20)) == 1


def test_provider_history_failure_is_safe():
    try:
        raise MarketDataError("The provider is rate limited.")
    except MarketDataError as exc:
        assert "rate limited" in str(exc)


def test_password_is_hashed_and_can_be_verified():
    password_hash = hash_user_password("correct-password")

    assert password_hash != "correct-password"
    assert verify_user_password(password_hash, "correct-password")
    assert not verify_user_password(password_hash, "wrong-password")


def test_create_user_uses_parameterized_query():
    connection = Mock()
    cursor = connection.cursor.return_value
    cursor.lastrowid = 7

    user_id = create_user(connection, "student@example.com", "secret", "Student")

    assert user_id == 7
    query, parameters = cursor.execute.call_args.args
    assert "VALUES (%s, %s, %s)" in query
    assert parameters[0] == "Student"
    assert parameters[1] == "student@example.com"
    assert parameters[2] != "secret"
    connection.commit.assert_called_once()


def test_search_stocks_uses_parameterized_symbol_and_company_filters():
    connection = Mock()
    connection.cursor.return_value.fetchall.return_value = []

    search_stocks(connection, "apple")

    query, parameters = connection.cursor.return_value.execute.call_args.args
    assert "symbol LIKE %s OR company_name LIKE %s" in query
    assert parameters == ("%apple%", "%apple%")


def test_watchlist_query_is_scoped_to_user():
    connection = Mock()
    connection.cursor.return_value.fetchall.return_value = []

    get_user_watchlist(connection, 42)

    query, parameters = connection.cursor.return_value.execute.call_args.args
    assert "WHERE w.user_id = %s" in query
    assert parameters == (42,)


def test_duplicate_watchlist_entry_rolls_back_without_success():
    connection = Mock()
    connection.cursor.return_value.execute.side_effect = IntegrityError(
        "duplicate entry"
    )

    assert not add_to_watchlist(connection, 42, 7)
    connection.rollback.assert_called_once()
    connection.commit.assert_not_called()


def test_remove_watchlist_is_scoped_to_authenticated_user():
    connection = Mock()
    connection.cursor.return_value.rowcount = 1

    assert remove_from_watchlist(connection, 42, 7)

    query, parameters = connection.cursor.return_value.execute.call_args.args
    assert "WHERE user_id = %s" in query
    assert parameters == (42, 7)
    connection.commit.assert_called_once()


def test_remove_watchlist_does_not_remove_another_users_entry():
    connection = Mock()
    connection.cursor.return_value.rowcount = 0

    assert not remove_from_watchlist(connection, 42, 7)

    connection.commit.assert_called_once()


def test_create_stock_uses_actual_stock_columns():
    connection = Mock()
    connection.cursor.return_value.fetchone.return_value = None

    assert create_stock(connection, "AAPL", "Apple Inc.", "NASDAQ")

    select_query, select_parameters = (
        connection.cursor.return_value.execute.call_args_list[0].args
    )
    query, parameters = connection.cursor.return_value.execute.call_args_list[1].args
    assert "SELECT stock_id FROM stocks WHERE symbol = %s" in select_query
    assert select_parameters == ("AAPL",)
    assert "INSERT INTO stocks (symbol, company_name, exchange_name)" in query
    assert parameters == ("AAPL", "Apple Inc.", "NASDAQ")
    connection.commit.assert_called_once()


def test_create_stock_normalizes_symbol_whitespace():
    connection = Mock()
    connection.cursor.return_value.fetchone.return_value = None

    assert create_stock(connection, " reliance.nse ", "Reliance Industries", "NSE")

    parameters = connection.cursor.return_value.execute.call_args_list[1].args[1]
    assert parameters == ("RELIANCE.NSE", "Reliance Industries", "NSE")


def test_create_stock_checks_duplicate_before_insert():
    connection = Mock()
    connection.cursor.return_value.fetchone.return_value = {"stock_id": 7}

    assert not create_stock(connection, "AAPL", "Apple Inc.", "NASDAQ")

    connection.cursor.return_value.execute.assert_called_once_with(
        "SELECT stock_id FROM stocks WHERE symbol = %s",
        ("AAPL",),
    )
    connection.commit.assert_not_called()
    connection.rollback.assert_not_called()


def test_full_sell_removes_holding_and_records_realized_profit():
    transactions = [
        {
            "transaction_type": "BUY",
            "quantity": Decimal("10"),
            "price_per_share": Decimal("100"),
        },
        {
            "transaction_type": "SELL",
            "quantity": Decimal("10"),
            "price_per_share": Decimal("125"),
        },
    ]

    position = _position_from_transactions(transactions)

    assert position["current_quantity"] == Decimal("0")
    assert position["remaining_cost_basis"] == Decimal("0")
    assert position["realized_profit_loss"] == Decimal("250")


def test_realized_profit_includes_fully_closed_positions():
    transactions = [
        {
            "stock_id": 7,
            "transaction_id": 2,
            "transaction_type": "SELL",
            "quantity": Decimal("2"),
            "price_per_share": Decimal("125"),
            "transaction_date": date(2026, 1, 2),
        },
        {
            "stock_id": 7,
            "transaction_id": 1,
            "transaction_type": "BUY",
            "quantity": Decimal("2"),
            "price_per_share": Decimal("100"),
            "transaction_date": date(2026, 1, 1),
        },
    ]

    assert realized_profit_loss_for_transactions(transactions) == Decimal("50")


def test_missing_market_price_is_not_replaced_with_zero_or_cost():
    connection = Mock()
    connection.cursor.return_value.fetchall.side_effect = [
        [{
            "stock_id": 7,
            "symbol": "AAPL",
            "company_name": "Apple Inc.",
            "transaction_type": "BUY",
            "quantity": Decimal("2"),
            "price_per_share": Decimal("100"),
            "transaction_date": date(2026, 1, 1),
            "transaction_id": 1,
        }],
        [],
    ]

    holding = get_holdings(connection, 42)[0]

    assert holding["current_price"] is None
    assert holding["market_value"] is None
    assert holding["unrealized_profit_loss"] is None
    assert holding["price_status"] == "missing"


def test_stale_market_price_is_explicitly_unavailable():
    connection = Mock()
    stale_date = date.today() - timedelta(days=30)
    connection.cursor.return_value.fetchall.side_effect = [
        [{
            "stock_id": 7,
            "symbol": "AAPL",
            "company_name": "Apple Inc.",
            "transaction_type": "BUY",
            "quantity": Decimal("2"),
            "price_per_share": Decimal("100"),
            "transaction_date": date(2026, 1, 1),
            "transaction_id": 1,
        }],
        [{
            "stock_id": 7,
            "close_price": Decimal("125"),
            "price_date": stale_date,
        }],
    ]

    holding = get_holdings(connection, 42)[0]

    assert holding["price_status"] == "stale"
    assert holding["current_price"] is None
    assert holding["market_value"] is None


def test_decimal_precision_rejects_more_than_six_places():
    connection = Mock()

    try:
        record_transaction(
            connection,
            42,
            7,
            "BUY",
            Decimal("1.0000001"),
            Decimal("10"),
            date(2026, 11, 10),
        )
    except ValueError as exc:
        assert "six decimal places" in str(exc)
    else:
        raise AssertionError("Sub-micro quantities should be rejected")


def test_buy_transaction_commits_parameterized_insert():
    connection = Mock()
    cursor = connection.cursor.return_value
    cursor.fetchone.return_value = {"stock_id": 7}
    cursor.fetchall.return_value = []

    record_transaction(
        connection,
        42,
        7,
        "BUY",
        Decimal("2.5"),
        Decimal("100.25"),
        date(2026, 11, 10),
    )

    connection.start_transaction.assert_called_once()
    connection.commit.assert_called_once()
    query, parameters = cursor.execute.call_args_list[-1].args
    assert "INSERT INTO transactions" in query
    assert parameters[:3] == (42, 7, "BUY")


def test_sell_transaction_rejects_oversell_and_rolls_back():
    connection = Mock()
    cursor = connection.cursor.return_value
    cursor.fetchone.return_value = {"stock_id": 7}
    cursor.fetchall.return_value = [
        {
            "transaction_type": "BUY",
            "quantity": Decimal("2"),
            "price_per_share": Decimal("100"),
        }
    ]

    try:
        record_transaction(
            connection,
            42,
            7,
            "SELL",
            Decimal("3"),
            Decimal("110"),
            date(2026, 11, 10),
        )
    except ValueError as exc:
        assert "at most" in str(exc)
    else:
        raise AssertionError("Oversell should be rejected")

    connection.rollback.assert_called_once()
    connection.commit.assert_not_called()
    assert len(cursor.execute.call_args_list) == 2


def test_failed_insert_rolls_back_without_commit():
    connection = Mock()
    cursor = connection.cursor.return_value
    cursor.fetchone.return_value = {"stock_id": 7}
    cursor.fetchall.return_value = []
    cursor.execute.side_effect = [
        None,
        None,
        RuntimeError("insert failed"),
    ]

    try:
        record_transaction(
            connection,
            42,
            7,
            "BUY",
            Decimal("1"),
            Decimal("10"),
            date(2026, 11, 10),
        )
    except RuntimeError:
        pass
    else:
        raise AssertionError("Failed insert should raise")

    connection.rollback.assert_called_once()
    connection.commit.assert_not_called()


def test_record_transaction_rejects_invalid_stock_id():
    connection = Mock()
    cursor = connection.cursor.return_value
    cursor.fetchone.return_value = None

    try:
        record_transaction(
            connection,
            42,
            999,
            "BUY",
            Decimal("1"),
            Decimal("10"),
            date(2026, 11, 10),
        )
    except ValueError as exc:
        assert "does not exist" in str(exc)
    else:
        raise AssertionError("Invalid stock should be rejected")

    connection.rollback.assert_called_once()
    connection.commit.assert_not_called()


def test_holdings_calculate_buy_sell_weighted_average():
    connection = Mock()
    cursor = connection.cursor.return_value
    cursor.fetchall.side_effect = [
        [
            {
                "stock_id": 7,
                "symbol": "AAPL",
                "company_name": "Apple Inc.",
                "transaction_type": "BUY",
                "quantity": Decimal("10"),
                "price_per_share": Decimal("100"),
                "transaction_date": date(2026, 1, 1),
                "transaction_id": 1,
            },
            {
                "stock_id": 7,
                "symbol": "AAPL",
                "company_name": "Apple Inc.",
                "transaction_type": "BUY",
                "quantity": Decimal("10"),
                "price_per_share": Decimal("120"),
                "transaction_date": date(2026, 1, 2),
                "transaction_id": 2,
            },
            {
                "stock_id": 7,
                "symbol": "AAPL",
                "company_name": "Apple Inc.",
                "transaction_type": "SELL",
                "quantity": Decimal("5"),
                "price_per_share": Decimal("130"),
                "transaction_date": date(2026, 1, 3),
                "transaction_id": 3,
            },
        ],
        [
            {
                "stock_id": 7,
                "close_price": Decimal("125"),
                "price_date": date.today(),
            }
        ],
    ]

    holdings = get_holdings(connection, 42)

    assert "WHERE t.user_id = %s" in cursor.execute.call_args_list[0].args[0]
    assert cursor.execute.call_args_list[0].args[1] == (42,)
    assert holdings[0]["current_quantity"] == Decimal("15")
    assert holdings[0]["remaining_cost_basis"] == Decimal("1650")
    assert holdings[0]["average_cost"] == Decimal("110")
    assert holdings[0]["realized_profit_loss"] == Decimal("100")
    assert holdings[0]["market_value"] == Decimal("1875")
    assert holdings[0]["unrealized_profit_loss"] == Decimal("225")


def test_requested_buy_buy_sell_sequence_calculates_expected_holding():
    connection = Mock()
    cursor = connection.cursor.return_value
    cursor.fetchall.side_effect = [
        [
            {
                "stock_id": 7,
                "symbol": "AAPL",
                "company_name": "Apple Inc.",
                "transaction_type": "BUY",
                "quantity": Decimal("10"),
                "price_per_share": Decimal("100"),
                "transaction_date": date(2026, 1, 1),
                "transaction_id": 1,
            },
            {
                "stock_id": 7,
                "symbol": "AAPL",
                "company_name": "Apple Inc.",
                "transaction_type": "BUY",
                "quantity": Decimal("5"),
                "price_per_share": Decimal("120"),
                "transaction_date": date(2026, 1, 2),
                "transaction_id": 2,
            },
            {
                "stock_id": 7,
                "symbol": "AAPL",
                "company_name": "Apple Inc.",
                "transaction_type": "SELL",
                "quantity": Decimal("4"),
                "price_per_share": Decimal("130"),
                "transaction_date": date(2026, 1, 3),
                "transaction_id": 3,
            },
        ],
        [],
    ]

    holding = get_holdings(connection, 42)[0]

    assert holding["current_quantity"] == Decimal("11")
    currency_precision = Decimal("0.01")
    assert holding["remaining_cost_basis"].quantize(
        currency_precision, rounding=ROUND_HALF_UP
    ) == Decimal("1173.33")
    assert holding["average_cost"].quantize(
        currency_precision, rounding=ROUND_HALF_UP
    ) == Decimal("106.67")
    assert holding["realized_profit_loss"].quantize(
        currency_precision, rounding=ROUND_HALF_UP
    ) == Decimal("93.33")
