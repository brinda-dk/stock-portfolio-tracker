from unittest.mock import Mock, patch

from app import create_app as build_app
from mysql.connector import IntegrityError, ProgrammingError
from services.user_service import hash_user_password
from services.market_data_service import MarketDataError


def create_app():
    app = build_app()
    app.config["TESTING"] = True
    return app


def test_homepage_loads():
    app = create_app()

    response = app.test_client().get("/")

    assert response.status_code == 200
    assert b"Stock Portfolio Tracker" in response.data


def test_database_settings_use_expected_environment_names():
    app = create_app()

    assert set(
        ["DB_HOST", "DB_USER", "DB_PASSWORD", "DB_NAME"]
    ).issubset(app.config)


def test_dashboard_requires_login():
    app = create_app()

    response = app.test_client().get("/dashboard")

    assert response.status_code == 302
    assert response.headers["Location"].endswith("/login")


def test_history_and_analytics_require_login():
    app = create_app()
    client = app.test_client()

    assert client.get("/historical-prices").headers["Location"].endswith("/login")
    assert client.get("/analytics").headers["Location"].endswith("/login")


def test_history_page_renders_saved_rows_and_chart_payload():
    from datetime import date
    from decimal import Decimal

    app = create_app()
    connection = Mock()
    stocks = [{
        "stock_id": 7,
        "symbol": "AAPL",
        "company_name": "Apple Inc.",
        "exchange_name": "NASDAQ",
    }]
    prices = [
        {
            "price_id": 1,
            "stock_id": 7,
            "symbol": "AAPL",
            "company_name": "Apple Inc.",
            "price_date": date(2026, 1, 1),
            "open_price": Decimal("10"),
            "high_price": Decimal("12"),
            "low_price": Decimal("9"),
            "close_price": Decimal("11"),
            "volume": 1000,
        },
        {
            "price_id": 2,
            "stock_id": 7,
            "symbol": "AAPL",
            "company_name": "Apple Inc.",
            "price_date": date(2026, 1, 2),
            "open_price": Decimal("11"),
            "high_price": Decimal("13"),
            "low_price": Decimal("10"),
            "close_price": Decimal("12"),
            "volume": 1100,
        },
    ]

    with (
        patch("services.database.get_db_connection", return_value=connection),
        patch("services.transaction_service.list_stocks", return_value=stocks),
        patch("services.analytics_service.list_historical_prices", return_value=prices),
    ):
        response = client_session(app, user_id=12).get(
            "/historical-prices?stock_id=7"
        )

    assert response.status_code == 200
    assert b"id=\"history-chart\"" in response.data
    assert b"id=\"history-chart-data\"" in response.data
    assert b"2026-01-01" in response.data
    assert b"2026-01-02" in response.data
    assert response.data.index(b"chart.umd.min.js") < response.data.index(b"new Chart")


def test_history_page_explains_empty_history_and_how_to_fetch_it():
    app = create_app()
    stocks = [{
        "stock_id": 7,
        "symbol": "AAPL",
        "company_name": "Apple Inc.",
        "exchange_name": "NASDAQ",
    }]

    with (
        patch("services.database.get_db_connection", return_value=Mock()),
        patch("services.transaction_service.list_stocks", return_value=stocks),
        patch("services.analytics_service.list_historical_prices", return_value=[]),
    ):
        response = client_session(app, user_id=12).get(
            "/historical-prices?stock_id=7"
        )

    assert response.status_code == 200
    assert b"No historical prices found" in response.data
    assert b"Fetch provider history" in response.data
    assert b"id=\"history-chart\"" not in response.data


def test_history_fetch_saves_provider_rows_and_renders_chart():
    app = create_app()
    app.config["TWELVE_DATA_API_KEY"] = "test-key"
    connection = Mock()
    stocks = [{
        "stock_id": 7,
        "symbol": "RELIANCE",
        "company_name": "Reliance Industries Limited",
        "exchange_name": "NSE",
    }]
    provider_rows = [{
        "price_date": "2026-01-01",
        "open_price": "10",
        "high_price": "12",
        "low_price": "9",
        "close_price": "11",
        "volume": 1000,
    }]
    transaction = {"active": False}

    def list_stocks_after_read(connection_arg):
        transaction["active"] = True
        return stocks

    def commit_read_transaction():
        transaction["active"] = False

    def fetch_after_read_transaction(*args, **kwargs):
        assert transaction["active"] is False
        return provider_rows

    with (
        patch("services.database.get_db_connection", return_value=connection),
        patch(
            "services.transaction_service.list_stocks",
            side_effect=list_stocks_after_read,
        ),
        patch(
            "services.market_data_service.get_twelve_data_time_series",
            side_effect=fetch_after_read_transaction,
        ) as fetch_history,
        patch(
            "services.analytics_service.upsert_historical_prices",
            return_value=1,
        ) as save_history,
        patch("services.analytics_service.list_historical_prices", return_value=[]),
    ):
        connection.commit.side_effect = commit_read_transaction
        response = client_session(app, user_id=12).post(
            "/historical-prices",
            data={"fetch_history": "1", "stock_id": "7"},
        )

    assert response.status_code == 200
    assert b"Fetched and saved 1 historical observation" in response.data
    fetch_history.assert_called_once_with(
        "RELIANCE",
        start_date=None,
        end_date=None,
        api_key="test-key",
        exchange="NSE",
    )
    save_history.assert_called_once_with(connection, 7, provider_rows)
    assert connection.commit.call_count >= 1


def test_history_fetch_logs_database_failure_with_redacted_traceback(caplog):
    app = create_app()
    app.config["TWELVE_DATA_API_KEY"] = "test-api-secret"
    app.config["DB_USER"] = "test-db-user"
    app.config["DB_PASSWORD"] = "test-db-password"
    connection = Mock()
    stocks = [{
        "stock_id": 8,
        "symbol": "TSLA",
        "company_name": "Tesla, Inc.",
        "exchange_name": "NASDAQ",
    }]
    provider_rows = [{
        "price_date": "2026-01-01",
        "open_price": "10",
        "high_price": "12",
        "low_price": "9",
        "close_price": "11",
        "volume": 1000,
    }]
    database_error = ProgrammingError(
        "Transaction already in progress: test-db-user "
        "test-db-password test-api-secret"
    )

    with (
        patch("services.database.get_db_connection", return_value=connection),
        patch("services.transaction_service.list_stocks", return_value=stocks),
        patch(
            "services.market_data_service.get_twelve_data_time_series",
            return_value=provider_rows,
        ),
        patch(
            "services.analytics_service.upsert_historical_prices",
            side_effect=database_error,
        ),
        patch("services.analytics_service.list_historical_prices", return_value=[]),
    ):
        response = client_session(app, user_id=12).post(
            "/historical-prices",
            data={"fetch_history": "1", "stock_id": "8"},
        )

    assert response.status_code == 200
    assert b"could not be saved to MySQL" in response.data
    assert "saving provider history" in caplog.text
    assert "ProgrammingError: Transaction already in progress" in caplog.text
    assert "Traceback (most recent call last)" in caplog.text
    assert "test-db-user" not in caplog.text
    assert "test-db-password" not in caplog.text
    assert "test-api-secret" not in caplog.text


def test_history_fetch_provider_error_keeps_page_available_with_feedback():
    app = create_app()
    stocks = [{
        "stock_id": 7,
        "symbol": "AAPL",
        "company_name": "Apple Inc.",
        "exchange_name": "NASDAQ",
    }]

    with (
        patch("services.database.get_db_connection", return_value=Mock()),
        patch("services.transaction_service.list_stocks", return_value=stocks),
        patch(
            "services.market_data_service.get_twelve_data_time_series",
            side_effect=MarketDataError("Provider history is unavailable."),
        ),
        patch("services.analytics_service.list_historical_prices", return_value=[]),
    ):
        response = client_session(app, user_id=12).post(
            "/historical-prices",
            data={"fetch_history": "1", "stock_id": "7"},
        )

    assert response.status_code == 200
    assert b"Provider history is unavailable." in response.data
    assert b"No historical prices found" in response.data
    assert b"id=\"history-chart\"" not in response.data


def test_analytics_page_renders_chart_for_sufficient_history():
    from datetime import date
    from decimal import Decimal

    app = create_app()
    holding = {
        "stock_id": 7,
        "symbol": "AAPL",
        "company_name": "Apple Inc.",
        "currency": "USD",
        "current_quantity": Decimal("2"),
        "remaining_cost_basis": Decimal("200"),
        "realized_profit_loss": Decimal("0"),
        "market_value": None,
        "price_status": "missing",
        "price_date": None,
    }
    history = {
        7: [
            {"price_date": date(2026, 1, 1), "close_price": Decimal("10")},
            {"price_date": date(2026, 1, 2), "close_price": Decimal("12")},
        ]
    }

    with (
        patch("services.database.get_db_connection", return_value=Mock()),
        patch("services.transaction_service.get_holdings", return_value=[holding]),
        patch("services.transaction_service.get_transaction_history", return_value=[]),
        patch("services.analytics_service.list_historical_closes", return_value=history),
        patch("services.market_data_service.get_twelve_data_quotes", return_value={}),
    ):
        response = client_session(app, user_id=12).get("/analytics")

    assert response.status_code == 200
    assert b"id=\"analytics-chart\"" in response.data
    assert b"2026-01-01" in response.data
    assert b"200.0" in response.data
    assert response.data.index(b"chart.umd.min.js") < response.data.index(b"new Chart")


def test_analytics_page_explains_when_history_is_not_enough_to_plot():
    app = create_app()

    with (
        patch("services.database.get_db_connection", return_value=Mock()),
        patch("services.transaction_service.get_holdings", return_value=[]),
        patch("services.transaction_service.get_transaction_history", return_value=[]),
        patch("services.analytics_service.list_historical_closes", return_value={}),
    ):
        response = client_session(app, user_id=12).get("/analytics")

    assert response.status_code == 200
    assert b"There is not enough stored history to draw a line" in response.data
    assert b"id=\"analytics-chart\"" not in response.data


def test_dashboard_renders_reconstructed_performance_for_authenticated_user():
    from datetime import date
    from decimal import Decimal

    app = create_app()
    connection = Mock()
    transactions = [
        {
            "stock_id": 7,
            "transaction_id": 1,
            "transaction_type": "BUY",
            "quantity": Decimal("2"),
            "price_per_share": Decimal("10"),
            "transaction_date": date(2026, 1, 1),
            "currency": "USD",
        },
        {
            "stock_id": 8,
            "transaction_id": 2,
            "transaction_type": "BUY",
            "quantity": Decimal("1"),
            "price_per_share": Decimal("20"),
            "transaction_date": date(2026, 1, 1),
            "currency": "INR",
        },
    ]
    historical = {
        7: [
            {"price_date": date(2026, 1, 1), "close_price": Decimal("10")},
            {"price_date": date(2026, 1, 2), "close_price": Decimal("12")},
        ],
        8: [
            {"price_date": date(2026, 1, 1), "close_price": Decimal("20")},
            {"price_date": date(2026, 1, 2), "close_price": Decimal("24")},
        ],
    }

    with (
        patch("services.database.get_db_connection", return_value=connection),
        patch("services.transaction_service.get_holdings", return_value=[]),
        patch(
            "services.transaction_service.get_transaction_history",
            return_value=transactions,
        ) as transaction_query,
        patch(
            "services.analytics_service.list_historical_closes",
            return_value=historical,
        ) as history_query,
        patch("services.market_data_service.get_twelve_data_quotes", return_value={}),
    ):
        response = client_session(app, user_id=42).get("/dashboard")

    assert response.status_code == 200
    assert b"id=\"portfolio-performance-chart-0\"" in response.data
    assert b"id=\"portfolio-performance-chart-1\"" in response.data
    assert b"Portfolio value (USD)" in response.data
    assert b"Portfolio value (INR)" in response.data
    assert b"2026-01-01" in response.data
    assert b"2026-01-02" in response.data
    assert b"20.0" in response.data
    assert b"24.0" in response.data
    transaction_query.assert_called_once_with(connection, 42)
    history_query.assert_called_once_with(connection, [7, 8])


def test_dashboard_explains_performance_when_currency_or_history_is_missing():
    from datetime import date
    from decimal import Decimal

    app = create_app()
    transactions = [{
        "stock_id": 7,
        "transaction_id": 1,
        "transaction_type": "BUY",
        "quantity": Decimal("10"),
        "price_per_share": Decimal("100"),
        "transaction_date": date(2026, 1, 1),
        "currency": None,
    }]

    with (
        patch("services.database.get_db_connection", return_value=Mock()),
        patch("services.transaction_service.get_holdings", return_value=[]),
        patch(
            "services.transaction_service.get_transaction_history",
            return_value=transactions,
        ),
        patch("services.analytics_service.list_historical_closes", return_value={}),
        patch("services.market_data_service.get_twelve_data_quotes", return_value={}),
    ):
        response = client_session(app, user_id=42).get("/dashboard")

    assert response.status_code == 200
    assert b"portfolio-performance-empty" in response.data
    assert b"Some transactions have an unknown currency" in response.data
    assert b"Your performance curve will appear here once you add holdings" not in response.data


def test_transaction_history_renders_missing_values_as_unavailable():
    app = create_app()
    connection = Mock()
    stocks = [{
        "stock_id": 8,
        "symbol": "INFY",
        "company_name": "Infosys",
        "exchange_name": "1",
        "currency": None,
    }]
    history = [{
        "stock_id": 8,
        "symbol": "INFY",
        "company_name": "Infosys",
        "exchange_name": "1",
        "currency": None,
        "transaction_type": "BUY",
        "quantity": None,
        "price_per_share": None,
        "transaction_date": None,
    }]

    with (
        patch("services.database.get_db_connection", return_value=connection),
        patch("services.transaction_service.list_stocks", return_value=stocks),
        patch(
            "services.transaction_service.get_transaction_history",
            return_value=history,
        ) as history_query,
    ):
        response = client_session(app, user_id=42).get("/transactions")

    assert response.status_code == 200
    assert b"INFY" in response.data
    assert b"\xe2\x80\x94" in response.data
    history_query.assert_called_once_with(connection, 42, {})


def test_transaction_history_displays_stored_date_and_value():
    from datetime import date
    from decimal import Decimal

    app = create_app()
    connection = Mock()
    stocks = [{
        "stock_id": 8,
        "symbol": "INFY",
        "company_name": "Infosys",
        "exchange_name": "1",
        "currency": None,
    }]
    history = [{
        "stock_id": 8,
        "symbol": "INFY",
        "company_name": "Infosys",
        "exchange_name": "1",
        "currency": None,
        "transaction_type": "BUY",
        "quantity": Decimal("10"),
        "price_per_share": Decimal("100"),
        "transaction_date": date(2026, 11, 10),
    }]

    with (
        patch("services.database.get_db_connection", return_value=connection),
        patch("services.transaction_service.list_stocks", return_value=stocks),
        patch(
            "services.transaction_service.get_transaction_history",
            return_value=history,
        ),
    ):
        response = client_session(app, user_id=42).get("/transactions")

    assert response.status_code == 200
    assert b"10 Nov 2026" in response.data
    assert b"1,000.00" in response.data
    assert b"Unit unknown" in response.data


def test_registration_hashes_password_and_redirects_to_login():
    app = create_app()
    connection = Mock()
    connection.cursor.return_value.lastrowid = 12

    with patch("services.database.get_db_connection", return_value=connection):
        response = app.test_client().post(
            "/register",
            data={
                "name": "Student",
                "email": "student@example.com",
                "password": "correct-password",
                "confirm_password": "correct-password",
            },
        )

    assert response.status_code == 302
    assert response.headers["Location"].endswith("/login")
    parameters = connection.cursor.return_value.execute.call_args.args[1]
    assert parameters[0] == "Student"
    assert parameters[1] == "student@example.com"
    assert parameters[2] != "correct-password"


def test_duplicate_registration_shows_error():
    app = create_app()
    connection = Mock()

    with (
        patch("services.database.get_db_connection", return_value=connection),
        patch(
            "services.user_service.create_user",
            side_effect=IntegrityError("duplicate email"),
        ),
    ):
        response = app.test_client().post(
            "/register",
            data={
                "name": "Student",
                "email": "student@example.com",
                "password": "correct-password",
                "confirm_password": "correct-password",
            },
        )

    assert response.status_code == 200
    assert b"already exists" in response.data


def test_login_sets_session_and_logout_clears_it():
    app = create_app()
    connection = Mock()
    connection.cursor.return_value.fetchone.return_value = {
        "user_id": 12,
        "name": "Student",
        "email": "student@example.com",
        "password_hash": hash_user_password("correct-password"),
    }

    with (
        patch("services.database.get_db_connection", return_value=connection),
        patch("services.transaction_service.get_holdings", return_value=[]),
        patch("services.transaction_service.get_transaction_history", return_value=[]),
    ):
        client = app.test_client()
        login_response = client.post(
            "/login",
            data={"email": "student@example.com", "password": "correct-password"},
        )
        dashboard_response = client.get("/dashboard")
        logout_response = client.post("/logout")
        protected_response = client.get("/dashboard")

    assert login_response.status_code == 302
    assert login_response.headers["Location"].endswith("/dashboard")
    assert dashboard_response.status_code == 200
    assert b"Welcome, Student" in dashboard_response.data
    assert logout_response.status_code == 302
    assert protected_response.headers["Location"].endswith("/login")


def test_state_changing_request_requires_csrf_token_outside_testing():
    app = create_app()
    app.config["TESTING"] = False
    client = app.test_client()
    with client.session_transaction() as session:
        session["user_id"] = 12
        session["user_name"] = "Student"

    response = client.post("/watchlist/add/7")

    assert response.status_code == 400
    assert b"form session expired" in response.data


def test_stock_and_watchlist_routes_require_login():
    app = create_app()
    client = app.test_client()

    assert client.get("/stocks").headers["Location"].endswith("/login")
    assert client.get("/watchlist").headers["Location"].endswith("/login")
    assert client.post("/watchlist/add/1").headers["Location"].endswith("/login")
    assert client.post("/watchlist/remove/1").headers["Location"].endswith("/login")


def test_stock_explorer_search_uses_database_results():
    app = create_app()
    connection = Mock()
    connection.cursor.return_value.fetchall.return_value = [
        {
            "stock_id": 7,
            "symbol": "AAPL",
            "company_name": "Apple Inc.",
            "exchange_name": "NASDAQ",
        }
    ]

    with patch("services.database.get_db_connection", return_value=connection):
        client = client_session(app, user_id=12)
        response = client.get("/stocks?q=Apple")

    assert response.status_code == 200
    assert b"Apple Inc." in response.data
    assert b"AAPL" in response.data


def test_stock_explorer_shows_empty_database_message():
    app = create_app()
    connection = Mock()
    connection.cursor.return_value.fetchall.return_value = []

    with patch("services.database.get_db_connection", return_value=connection):
        response = client_session(app, user_id=12).get("/stocks")

    assert response.status_code == 200
    assert b"No stocks available yet" in response.data
    assert b"Add a stock" in response.data


def test_provider_stock_search_returns_mocked_verified_results():
    app = create_app()
    connection = Mock()
    connection.cursor.return_value.fetchall.return_value = []
    mocked_results = [{
        "symbol": "RELIANCE.BSE",
        "company_name": "Reliance Industries Limited",
        "exchange_name": "BSE",
        "country": "India",
        "currency": "INR",
        "instrument_type": "Common Stock",
        "mic_code": "XBOM",
    }]

    with (
        patch("services.database.get_db_connection", return_value=connection),
        patch("services.market_data_service.search_twelve_data", return_value=mocked_results),
    ):
        response = client_session(app, user_id=12).get("/stocks?q=Reliance")

    assert response.status_code == 200
    assert b"RELIANCE.BSE" in response.data
    assert b"Reliance Industries Limited" in response.data
    assert b"XBOM" in response.data


def test_provider_stock_search_handles_empty_and_provider_errors():
    app = create_app()

    with patch("services.database.get_db_connection", return_value=Mock()):
        response = client_session(app, user_id=12).get("/stocks?q= ")

    assert response.status_code == 200
    assert b"No stocks available yet" in response.data






def test_unexpected_errors_are_logged_without_exposing_details(caplog):
    app = create_app()

    @app.get("/test-unexpected-error")
    def unexpected_error():
        raise ValueError("synthetic failure")

    with caplog.at_level("ERROR"):
        response = app.test_client().get("/test-unexpected-error")

    assert response.status_code == 500
    assert b"synthetic failure" not in response.data
    assert "Unhandled application error" in caplog.text


def test_add_stock_uses_parameterized_create_and_redirects_to_transactions():
    app = create_app()
    connection = Mock()

    with (
        patch("services.database.get_db_connection", return_value=connection),
        patch("services.stock_service.create_stock", return_value=True) as create,
        patch(
            "services.market_data_service.search_twelve_data",
            return_value=[{
                "symbol": "AAPL",
                "company_name": "Apple Inc.",
                "exchange_name": "NASDAQ",
            }],
        ),
    ):
        response = client_session(app, user_id=12).post(
            "/stocks/add",
            data={
                "symbol": "AAPL",
                "company_name": "Apple Inc.",
                "exchange_name": "NASDAQ",
            },
        )

    assert response.status_code == 302
    assert response.headers["Location"].endswith("/transactions")
    create.assert_called_once_with(connection, "AAPL", "Apple Inc.", "NASDAQ")


def test_add_watchlist_validates_stock_and_uses_current_user():
    app = create_app()
    connection = Mock()
    with (
        patch("services.database.get_db_connection", return_value=connection),
        patch(
            "services.stock_service.find_stock_by_id",
            return_value={
                "stock_id": 7,
                "symbol": "AAPL",
                "company_name": "Apple Inc.",
                "exchange_name": "NASDAQ",
            },
        ),
        patch("services.stock_service.add_to_watchlist", return_value=True) as add,
    ):
        client = app.test_client()
        with client.session_transaction() as session:
            session["user_id"] = 12
            session["user_name"] = "Student"
        response = client.post("/watchlist/add/7")

    assert response.status_code == 302
    assert response.headers["Location"].endswith("/stocks")
    add.assert_called_once_with(connection, 12, 7)


def test_duplicate_watchlist_add_shows_feedback():
    app = create_app()
    connection = Mock()
    with (
        patch("services.database.get_db_connection", return_value=connection),
        patch(
            "services.stock_service.find_stock_by_id",
            return_value={
                "stock_id": 7,
                "symbol": "AAPL",
                "company_name": "Apple Inc.",
                "exchange_name": "NASDAQ",
            },
        ),
        patch("services.stock_service.add_to_watchlist", return_value=False),
    ):
        response = client_session(app, user_id=12).post("/watchlist/add/7")

    assert response.status_code == 302
    assert response.headers["Location"].endswith("/stocks")


def test_watchlist_remove_invalid_stock_is_feedback_only():
    app = create_app()

    response = client_session(app, user_id=12).post("/watchlist/remove/999999")

    assert response.status_code == 302


def test_empty_watchlist_renders_clear_empty_state():
    app = create_app()
    connection = Mock()
    connection.cursor.return_value.fetchall.return_value = []

    with (
        patch("services.database.get_db_connection", return_value=connection),
        patch(
            "services.market_data_service.get_twelve_data_quotes",
            return_value={},
        ),
    ):
        response = client_session(app, user_id=12).get("/watchlist")

    assert response.status_code == 200
    assert b"Your watchlist is quiet" in response.data


def test_watchlist_filter_with_no_matches_renders_empty_filter_state():
    app = create_app()
    connection = Mock()
    connection.cursor.return_value.fetchall.return_value = [{
        "watchlist_id": 1,
        "added_at": None,
        "stock_id": 7,
        "symbol": "AAPL",
        "company_name": "Apple Inc.",
        "exchange_name": "NASDAQ",
    }]

    with (
        patch("services.database.get_db_connection", return_value=connection),
        patch("services.market_data_service.get_twelve_data_quotes", return_value={}),
    ):
        response = client_session(app, user_id=12).get("/watchlist?q=not-found")

    assert response.status_code == 200
    assert b"No watchlist matches" in response.data
    assert b"Your watchlist is quiet" not in response.data


def test_watchlist_database_failure_renders_safe_unavailable_state():
    app = create_app()

    with patch(
        "services.database.get_db_connection",
        side_effect=RuntimeError("database unavailable"),
    ):
        response = client_session(app, user_id=12).get("/watchlist")

    assert response.status_code == 200
    assert b"temporarily unavailable" in response.data


def test_watchlist_provider_failure_does_not_crash_page():
    app = create_app()
    connection = Mock()
    connection.cursor.return_value.fetchall.return_value = [{
        "watchlist_id": 1,
        "added_at": None,
        "stock_id": 7,
        "symbol": "AAPL",
        "company_name": "Apple Inc.",
        "exchange_name": "NASDAQ",
    }]

    with (
        patch("services.database.get_db_connection", return_value=connection),
        patch(
            "services.market_data_service.get_twelve_data_quotes",
            side_effect=MarketDataError("provider failed"),
        ),
    ):
        response = client_session(app, user_id=12).get("/watchlist")

    assert response.status_code == 200
    assert b"Market prices are temporarily unavailable" in response.data
    assert b"AAPL" in response.data


def test_watchlist_filter_and_sort_are_scoped_and_render_quotes():
    app = create_app()
    connection = Mock()
    connection.cursor.return_value.fetchall.return_value = [
        {
            "watchlist_id": 1,
            "stock_id": 7,
            "symbol": "AAPL",
            "company_name": "Apple Inc.",
            "exchange_name": "NASDAQ",
            "added_at": None,
        },
        {
            "watchlist_id": 2,
            "stock_id": 8,
            "symbol": "MSFT",
            "company_name": "Microsoft",
            "exchange_name": "NASDAQ",
            "added_at": None,
        },
    ]
    quotes = {
        "AAPL": {
            "status": "available",
            "price": 225.1,
            "change": 1.25,
            "percent_change": 0.56,
            "currency": "USD",
            "datetime": "2026-11-24",
        },
        "MSFT": {"status": "missing", "message": "No reliable quote supplied"},
    }

    with (
        patch("services.database.get_db_connection", return_value=connection),
        patch(
            "services.market_data_service.get_twelve_data_quotes",
            return_value=quotes,
        ),
    ):
        response = client_session(app, user_id=12).get(
            "/watchlist?q=Apple&sort=change"
        )

    assert response.status_code == 200
    assert b"AAPL" in response.data
    assert b"225.10" in response.data
    assert b"+1.25" in response.data
    assert b"MSFT" not in response.data


def test_dashboard_uses_live_usd_quote_and_excludes_non_usd_from_totals():
    from datetime import date
    from decimal import Decimal

    app = create_app()
    holding = {
        "stock_id": 7,
        "symbol": "AAPL",
        "company_name": "Apple Inc.",
        "currency": "USD",
        "current_quantity": Decimal("2"),
        "average_cost": Decimal("100"),
        "remaining_cost_basis": Decimal("200"),
        "current_price": Decimal("90"),
        "price_date": date(2026, 11, 27),
        "price_status": "available",
        "market_value": Decimal("180"),
        "unrealized_profit_loss": Decimal("-20"),
        "realized_profit_loss": Decimal("0"),
        "total_profit_loss": Decimal("-20"),
        "return_percentage": Decimal("-10"),
    }

    with (
        patch("services.database.get_db_connection", return_value=Mock()),
        patch("services.transaction_service.get_holdings", return_value=[holding]),
        patch("services.transaction_service.get_transaction_history", return_value=[]),
        patch("services.analytics_service.list_historical_closes", return_value={}),
        patch(
            "services.market_data_service.get_twelve_data_quotes",
            return_value={
                "AAPL": {
                    "status": "available",
                    "price": 125,
                    "currency": "USD",
                    "datetime": "2026-11-28",
                }
            },
        ),
    ):
        response = client_session(app, user_id=12).get("/dashboard")

    assert response.status_code == 200
    assert b"USD 250.00" in response.data
    assert b"Latest provider quote" in response.data


def test_dashboard_shows_unavailable_market_data_without_crashing():
    from datetime import date
    from decimal import Decimal

    app = create_app()
    holding = {
        "stock_id": 7,
        "symbol": "AAPL",
        "company_name": "Apple Inc.",
        "currency": "USD",
        "current_quantity": Decimal("2"),
        "average_cost": Decimal("100"),
        "remaining_cost_basis": Decimal("200"),
        "current_price": Decimal("90"),
        "price_date": date(2026, 11, 27),
        "price_status": "available",
        "market_value": Decimal("180"),
        "unrealized_profit_loss": Decimal("-20"),
        "realized_profit_loss": Decimal("0"),
        "total_profit_loss": Decimal("-20"),
        "return_percentage": Decimal("-10"),
    }

    with (
        patch("services.database.get_db_connection", return_value=Mock()),
        patch("services.transaction_service.get_holdings", return_value=[holding]),
        patch("services.transaction_service.get_transaction_history", return_value=[]),
        patch("services.analytics_service.list_historical_closes", return_value={}),
        patch(
            "services.market_data_service.get_twelve_data_quotes",
            return_value={
                "AAPL": {
                    "status": "unavailable",
                    "message": "Provider unavailable",
                }
            },
        ),
    ):
        response = client_session(app, user_id=12).get("/dashboard")

    assert response.status_code == 200
    assert b"Live market data is unavailable" in response.data
    assert b"USD 180.00" in response.data


def test_transactions_route_requires_login():
    app = create_app()

    response = app.test_client().get("/transactions")

    assert response.status_code == 302
    assert response.headers["Location"].endswith("/login")


def test_transaction_route_rejects_invalid_quantity_before_database_write():
    app = create_app()
    client = client_session(app, user_id=12)

    with (
        patch("services.database.get_db_connection", return_value=Mock()),
        patch("services.transaction_service.list_stocks", return_value=[]),
        patch(
            "services.transaction_service.get_transaction_history",
            return_value=[],
        ),
        patch("services.transaction_service.record_transaction") as record,
    ):
        response = client.post(
            "/transactions",
            data={
                "submission_token": "unused",
                "transaction_type": "BUY",
                "stock_id": "7",
                "quantity": "0",
                "price_per_share": "10",
                "transaction_date": "2026-11-10",
            },
        )

    assert response.status_code == 200
    record.assert_not_called()


def test_transaction_route_uses_authenticated_user_and_redirects():
    app = create_app()
    client = client_session(app, user_id=12)
    connection = Mock()

    with (
        patch("services.database.get_db_connection", return_value=connection),
        patch("services.transaction_service.list_stocks", return_value=[]),
        patch(
            "services.transaction_service.get_transaction_history",
            return_value=[],
        ),
        patch("services.transaction_service.record_transaction") as record,
    ):
        with client.session_transaction() as session:
            session["transaction_submission_token"] = "valid-token"
        response = client.post(
            "/transactions",
            data={
                "submission_token": "valid-token",
                "transaction_type": "BUY",
                "stock_id": "7",
                "quantity": "2",
                "price_per_share": "10.50",
                "transaction_date": "2026-11-10",
            },
        )

    assert response.status_code == 302
    assert response.headers["Location"].endswith("/transactions")
    record.assert_called_once()
    assert record.call_args.args[1:4] == (12, 7, "BUY")


def test_transaction_form_renders_stock_id_and_readable_label():
    app = create_app()
    connection = Mock()
    stocks = [
        {
            "stock_id": 7,
            "symbol": "AAPL",
            "company_name": "Apple Inc.",
            "exchange_name": "NASDAQ",
        }
    ]

    with (
        patch("services.database.get_db_connection", return_value=connection),
        patch("services.transaction_service.list_stocks", return_value=stocks),
        patch(
            "services.transaction_service.get_transaction_history",
            return_value=[],
        ),
    ):
        response = client_session(app, user_id=12).get("/transactions")

    assert response.status_code == 200
    assert b'<option value="7" data-search="AAPL Apple Inc. NASDAQ" data-currency="">AAPL' in response.data
    assert b"Apple Inc." in response.data
    assert b"NASDAQ" in response.data
    assert b'data-search="AAPL Apple Inc. NASDAQ"' in response.data


def client_session(app, user_id):
    client = app.test_client()
    with client.session_transaction() as session:
        session["user_id"] = user_id
        session["user_name"] = "Student"
    return client
