import os
import hmac
import secrets
import traceback
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from functools import wraps

import click
from dotenv import load_dotenv
from flask import (
    Flask,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from mysql.connector import Error, IntegrityError
from werkzeug.exceptions import HTTPException

load_dotenv()


def create_app() -> Flask:
    app = Flask(__name__)
    print("========== APP.PY IS RUNNING ==========")
    app.config["DB_HOST"] = os.getenv("DB_HOST", "localhost")
    app.config["DB_USER"] = os.getenv("DB_USER", "root")
    app.config["DB_PASSWORD"] = os.getenv("DB_PASSWORD", "")
    app.config["DB_NAME"] = os.getenv("DB_NAME", "stock_portfolio")
    app.config["SECRET_KEY"] = os.getenv("SECRET_KEY") or os.urandom(32)
    app.config["TWELVE_DATA_API_KEY"] = os.getenv("TWELVE_DATA_API_KEY", "")
    app.config["SESSION_COOKIE_SECURE"] = os.getenv(
        "SESSION_COOKIE_SECURE", "0"
    ).lower() in {"1", "true", "yes"}
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
    )

    def log_history_database_error(stage: str) -> None:
        details = traceback.format_exc()
        for config_key in (
            "DB_USER",
            "DB_PASSWORD",
            "TWELVE_DATA_API_KEY",
        ):
            secret = app.config.get(config_key)
            if secret:
                details = details.replace(str(secret), "[REDACTED]")
        app.logger.error(
            "Historical data database failure during %s:\n%s",
            stage,
            details,
        )

    @app.context_processor
    def csrf_context():
        if "csrf_token" not in session:
            session["csrf_token"] = secrets.token_urlsafe(32)
        return {"csrf_token": session["csrf_token"]}

    @app.before_request
    def validate_csrf():
        if request.method not in {"POST", "PUT", "PATCH", "DELETE"}:
            return None
        if app.config.get("TESTING"):
            return None
        expected = session.get("csrf_token")
        submitted = request.form.get("csrf_token", "")
        if not expected or not submitted or not hmac.compare_digest(expected, submitted):
            return render_template(
                "error.html",
                status_code=400,
                message="Your form session expired. Refresh the page and try again.",
            ), 400
        return None

    @app.errorhandler(RuntimeError)
    def handle_runtime_error(error):
        app.logger.exception("Application service failure")
        return render_template(
            "error.html",
            status_code=503,
            message="The database service is temporarily unavailable. Please try again.",
        ), 503

    @app.errorhandler(Exception)
    def handle_unexpected_error(error):
        if isinstance(error, HTTPException):
            return error
        app.logger.exception("Unhandled application error")
        return render_template(
            "error.html",
            status_code=500,
            message="Something went wrong while loading this page. Please try again.",
        ), 500

    def login_required(view):
        @wraps(view)
        def wrapped_view(*args, **kwargs):
            if "user_id" not in session:
                flash("Please log in to continue.", "warning")
                return redirect(url_for("login"))
            return view(*args, **kwargs)

        return wrapped_view

    def apply_live_market_quotes(holdings):
        if not holdings:
            return holdings, None

        from services.analytics_service import apply_market_quotes
        from services.market_data_service import (
            MarketDataError,
            get_twelve_data_quotes,
        )

        try:
            quotes = get_twelve_data_quotes(
                [holding["symbol"] for holding in holdings],
                api_key=app.config["TWELVE_DATA_API_KEY"],
            )
        except (MarketDataError, OSError, TimeoutError, TypeError, ValueError):
            app.logger.warning("Portfolio market-data request failed safely")
            return holdings, (
                "Live market data is temporarily unavailable; reliable stored "
                "closing prices are shown where available."
            )

        updated_holdings = apply_market_quotes(holdings, quotes)
        unsupported_currency = any(
            holding.get("price_status") == "unsupported_currency"
            for holding in updated_holdings
        )
        unavailable_quote = any(
            quotes.get(holding["symbol"], {}).get("status") != "available"
            for holding in holdings
        )
        message = None
        if unsupported_currency:
            message = (
                "A quote currency could not be matched to the holding's known "
                "exchange currency. Those values are excluded from combined totals."
            )
        elif unavailable_quote:
            message = (
                "Live market data is unavailable for one or more holdings; reliable "
                "stored closing prices are shown where available."
            )
        return updated_holdings, message

    @app.get("/")
    def home():
        return render_template("index.html")

    @app.route("/register", methods=["GET", "POST"])
    def register():
        if request.method == "POST":
            name = request.form.get("name", "").strip()
            email = request.form.get("email", "").strip().lower()
            password = request.form.get("password", "")
            confirm_password = request.form.get("confirm_password", "")

            if not name or not email or not password or not confirm_password:
                flash("All fields are required.", "danger")
            elif "@" not in email or "." not in email.rsplit("@", 1)[-1]:
                flash("Enter a valid email address.", "danger")
            elif len(password) < 8:
                flash("Password must be at least 8 characters.", "danger")
            elif password != confirm_password:
                flash("Passwords do not match.", "danger")
            else:
                from services.database import get_db_connection
                from services.user_service import create_user

                connection = get_db_connection()
                try:
                    create_user(connection, email, password, name)
                except IntegrityError:
                    flash("An account with that email already exists.", "danger")
                else:
                    flash("Registration successful. Please log in.", "success")
                    return redirect(url_for("login"))
                finally:
                    connection.close()

        return render_template("register.html")

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            email = request.form.get("email", "").strip().lower()
            password = request.form.get("password", "")

            if not email or not password:
                flash("Email and password are required.", "danger")
            else:
                from services.database import get_db_connection
                from services.user_service import (
                    find_user_by_email,
                    verify_user_password,
                )

                connection = get_db_connection()
                try:
                    user = find_user_by_email(connection, email)
                finally:
                    connection.close()

                if user and verify_user_password(user["password_hash"], password):
                    session.clear()
                    session["user_id"] = user["user_id"]
                    session["user_name"] = user["name"]
                    return redirect(url_for("dashboard"))
                flash("Invalid email or password.", "danger")

        return render_template("login.html")

    @app.post("/logout")
    def logout():
        session.clear()
        flash("You have been logged out.", "success")
        return redirect(url_for("home"))

    @app.get("/dashboard")
    @login_required
    def dashboard():
        print("========== ENTERED DASHBOARD FUNCTION ==========", flush=True)

        from services.database import get_db_connection
        from services.analytics_service import (
            calculate_portfolio_risk,
            list_historical_closes,
            prepare_portfolio_performance_data,
            portfolio_analytics,
        )
        from services.transaction_service import (
            get_holdings,
            get_transaction_history,
            realized_profit_loss_for_transactions,
        )

        connection = get_db_connection()
        try:
            holdings = get_holdings(connection, session["user_id"])
            transactions = get_transaction_history(connection, session["user_id"])
            historical_by_stock = list_historical_closes(
                connection,
                sorted({item["stock_id"] for item in transactions}),
            )
        finally:
            connection.close()
        performance_chart_data = prepare_portfolio_performance_data(
            transactions,
            historical_by_stock,
        )
        print("\n========== PERFORMANCE CHART DEBUG ==========")
        print("Transactions:", len(transactions))
        print("Historical stocks:", list(historical_by_stock.keys()))
        print("Chart data:", performance_chart_data)
        print("=============================================\n")
        holdings, market_data_message = apply_live_market_quotes(holdings)
        analytics = portfolio_analytics(
            holdings,
            realized_profit_loss_for_transactions(transactions),
            [item.get("currency") for item in transactions],
        )
        risk = calculate_portfolio_risk(
            holdings,
            concentration_threshold=os.getenv("RISK_CONCENTRATION_THRESHOLD", "30"),
            sector_threshold=os.getenv("RISK_SECTOR_THRESHOLD", "50"),
            drawdown_threshold=os.getenv("RISK_DRAWDOWN_THRESHOLD", "20"),
            volatility_threshold=os.getenv("RISK_VOLATILITY_THRESHOLD", "20"),
            historical_by_stock=historical_by_stock,
        )
        return render_template(
            "dashboard.html",
            user_name=session["user_name"],
            holdings=holdings,
            total_cost=analytics["total_invested"],
            total_value=analytics["current_value"],
            unrealized=analytics["unrealized"],
            realized=analytics["realized"],
            analytics=analytics,
            risk=risk,
            market_data_message=market_data_message,
            performance_chart_data=performance_chart_data,
        )

    @app.route("/historical-prices", methods=["GET", "POST"])
    @login_required
    def historical_prices():
        from services.analytics_service import (
            calculate_sma,
            import_historical_csv,
            list_historical_prices,
            prepare_chart_data,
            upsert_historical_prices,
        )
        from services.database import get_db_connection
        from services.transaction_service import list_stocks
        from services.market_data_service import (
            MarketDataError,
            get_twelve_data_time_series,
        )

        selected_stock = request.values.get("stock_id", "").strip()
        start_text = request.values.get("start_date", "").strip()
        end_text = request.values.get("end_date", "").strip()
        error = None
        start_date = end_date = None
        if start_text:
            try:
                start_date = date.fromisoformat(start_text)
            except ValueError:
                error = "Start date must be a valid date."
        if end_text:
            try:
                end_date = date.fromisoformat(end_text)
            except ValueError:
                error = "End date must be a valid date."
        if start_date and end_date and start_date > end_date:
            error = "Start date cannot be after end date."

        if request.method == "POST" and request.form.get("fetch_history") == "1":
            if not selected_stock.isdigit():
                flash("Select a valid stock before fetching history.", "danger")
            elif error:
                flash(error, "danger")
            else:
                connection = None
                database_stage = "opening the fetch connection"
                try:
                    connection = get_db_connection()
                    database_stage = "reading the selected stock"
                    stocks_for_fetch = list_stocks(connection)
                    selected = next(
                        (
                            stock for stock in stocks_for_fetch
                            if stock["stock_id"] == int(selected_stock)
                        ),
                        None,
                    )
                    connection.commit()
                    if selected is None:
                        flash("That stock does not exist.", "danger")
                    else:
                        database_stage = "fetching provider history"
                        provider_rows = get_twelve_data_time_series(
                            selected["symbol"],
                            start_date=start_date,
                            end_date=end_date,
                            api_key=app.config["TWELVE_DATA_API_KEY"],
                            exchange="NSE" if selected["symbol"] == "RELIANCE" else None,
                        )
                        print("Selected symbol:", selected["symbol"])
                        print("Fetched historical rows:", len(provider_rows))
                        print(
                            "First fetched row:",
                            provider_rows[0] if provider_rows else "No data",
                        )
                        database_stage = "saving provider history"
                        saved = upsert_historical_prices(
                            connection,
                            int(selected_stock),
                            provider_rows,
                        )
                        if saved:
                            flash(
                                f"Fetched and saved {saved} historical observation(s).",
                                "success",
                            )
                        else:
                            flash(
                                "No new historical observations were saved; existing "
                                "stock/date records are preserved.",
                                "warning",
                            )
                except (ValueError, MarketDataError) as exc:
                    flash(str(exc), "danger")
                except (Error, RuntimeError):
                    log_history_database_error(database_stage)
                    flash(
                        "Historical prices could not be saved to MySQL. "
                        "Check the Flask terminal for diagnostic details.",
                        "danger",
                    )
                finally:
                    if connection is not None:
                        connection.close()
        elif request.method == "POST":
            upload = request.files.get("price_file")
            if upload is None or not upload.filename.lower().endswith(".csv"):
                flash("Choose a CSV file to import.", "danger")
            else:
                connection = get_db_connection()
                try:
                    imported = import_historical_csv(connection, upload.read())
                except ValueError as exc:
                    flash(str(exc), "danger")
                else:
                    flash(f"Imported {imported} historical price record(s).", "success")
                finally:
                    connection.close()

        stocks = []
        prices = []
        connection = None
        database_stage = "opening the history display connection"
        try:
            connection = get_db_connection()
            database_stage = "loading the stock list"
            stocks = list_stocks(connection)
            connection.commit()
            if error is None and selected_stock.isdigit():
                database_stage = "loading saved historical prices"
                prices = list_historical_prices(
                    connection,
                    int(selected_stock),
                    start_date,
                    end_date,
                )
        except (Error, RuntimeError):
            log_history_database_error(database_stage)
            flash(
                "Historical prices could not be loaded from MySQL. "
                "Check the Flask terminal for diagnostic details.",
                "danger",
            )
        finally:
            if connection is not None:
                connection.close()
        if error:
            flash(error, "danger")
        chart_data = prepare_chart_data(prices)
        return render_template(
            "historical_prices.html",
            stocks=stocks,
            prices=prices,
            chart_data=chart_data,
            selected_stock=selected_stock,
            start_date=start_text,
            end_date=end_text,
            sma20=calculate_sma(prices, 20),
            sma50=calculate_sma(prices, 50),
        )

    @app.get("/analytics")
    @login_required
    def analytics():
        from services.analytics_service import (
            calculate_portfolio_risk,
            list_historical_closes,
            prepare_analytics_chart_data,
            portfolio_analytics,
        )
        from services.database import get_db_connection
        from services.transaction_service import (
            get_holdings,
            get_transaction_history,
            realized_profit_loss_for_transactions,
        )

        connection = get_db_connection()
        try:
            holdings = get_holdings(connection, session["user_id"])
            transactions = get_transaction_history(connection, session["user_id"])
            historical_by_stock = list_historical_closes(
                connection,
                [holding["stock_id"] for holding in holdings],
            )
        finally:
            connection.close()
        holdings, market_data_message = apply_live_market_quotes(holdings)
        analytics_chart_data = prepare_analytics_chart_data(
            holdings,
            historical_by_stock,
        )
        risk = calculate_portfolio_risk(
            holdings,
            concentration_threshold=os.getenv("RISK_CONCENTRATION_THRESHOLD", "30"),
            sector_threshold=os.getenv("RISK_SECTOR_THRESHOLD", "50"),
            drawdown_threshold=os.getenv("RISK_DRAWDOWN_THRESHOLD", "20"),
            volatility_threshold=os.getenv("RISK_VOLATILITY_THRESHOLD", "20"),
            historical_by_stock=historical_by_stock,
        )
        return render_template(
            "analytics.html",
            analytics=portfolio_analytics(
                holdings,
                realized_profit_loss_for_transactions(transactions),
                [item.get("currency") for item in transactions],
            ),
            holdings=holdings,
            risk=risk,
            market_data_message=market_data_message,
            analytics_chart_data=analytics_chart_data,
        )

    @app.route("/transactions", methods=["GET", "POST"])
    @login_required
    def transactions():
        from services.database import get_db_connection
        from services.transaction_service import (
            get_transaction_history,
            list_stocks,
            new_submission_token,
            record_transaction,
        )

        if "transaction_submission_token" not in session:
            session["transaction_submission_token"] = new_submission_token()

        if request.method == "POST":
            submitted_token = request.form.get("submission_token", "")
            transaction_type = request.form.get("transaction_type", "").upper()
            stock_id_text = request.form.get("stock_id", "")
            quantity_text = request.form.get("quantity", "").strip()
            price_text = request.form.get("price_per_share", "").strip()
            transaction_date_text = request.form.get("transaction_date", "").strip()

            if submitted_token != session.get("transaction_submission_token"):
                flash("This transaction form has already been submitted.", "warning")
            else:
                error = None
                try:
                    stock_id = int(stock_id_text)
                    quantity = Decimal(quantity_text)
                    price = Decimal(price_text)
                    transaction_date = date.fromisoformat(transaction_date_text)
                except (InvalidOperation, TypeError, ValueError):
                    error = "Enter a valid stock, quantity, price, and date."

                if error is None and transaction_type not in {"BUY", "SELL"}:
                    error = "Choose either Buy or Sell."
                elif error is None and (stock_id <= 0):
                    error = "Choose a valid stock."
                elif error is None and (
                    not quantity.is_finite()
                    or not price.is_finite()
                    or quantity <= 0
                    or price <= 0
                ):
                    error = "Quantity and price must both be greater than zero."

                if error:
                    flash(error, "danger")
                else:
                    connection = get_db_connection()
                    try:
                        record_transaction(
                            connection,
                            session["user_id"],
                            stock_id,
                            transaction_type,
                            quantity,
                            price,
                            transaction_date,
                        )
                    except ValueError as exc:
                        flash(str(exc), "danger")
                    else:
                        session.pop("transaction_submission_token", None)
                        flash("Transaction recorded successfully.", "success")
                        return redirect(url_for("transactions"))
                    finally:
                        connection.close()

        connection = get_db_connection()
        try:
            stocks = list_stocks(connection)
            filters = {}
            stock_filter = request.args.get("stock_id", "").strip()
            type_filter = request.args.get("transaction_type", "").upper()
            date_filter = request.args.get("transaction_date", "").strip()
            if stock_filter.isdigit():
                filters["stock_id"] = int(stock_filter)
            if type_filter in {"BUY", "SELL"}:
                filters["transaction_type"] = type_filter
            if date_filter:
                try:
                    filters["transaction_date"] = date.fromisoformat(date_filter)
                except ValueError:
                    flash("The history date filter is invalid.", "danger")
            history = get_transaction_history(
                connection,
                session["user_id"],
                filters,
            )
        finally:
            connection.close()
        return render_template(
            "transactions.html",
            stocks=stocks,
            history=history,
            today=date.today().isoformat(),
            filters=request.args,
            submission_token=session["transaction_submission_token"],
        )

    @app.get("/stocks")
    @login_required
    def stock_explorer():
        from services.database import get_db_connection
        from services.market_data_service import MarketDataError, search_twelve_data

        search_term = request.args.get("q", "").strip()
        provider_results = []
        provider_message = None
        if len(search_term) > 100:
            flash("Search text must be 100 characters or fewer.", "danger")
        elif search_term:
            try:
                provider_results = search_twelve_data(
                    search_term,
                    api_key=app.config["TWELVE_DATA_API_KEY"],
                )
            except ValueError as exc:
                provider_message = str(exc)
            except MarketDataError as exc:
                provider_message = str(exc)
            if not provider_results and not provider_message:
                provider_message = "No verified securities found. Try a ticker or company name."

        connection = get_db_connection()
        try:
            from services.stock_service import search_stocks
            local_stocks = search_stocks(connection, search_term) if search_term else []
        finally:
            connection.close()
        return render_template(
            "stocks.html",
            stocks=local_stocks,
            provider_results=provider_results,
            provider_message=provider_message,
            search_term=search_term,
            has_searched=bool(search_term),
        )

    @app.get("/stocks/search")
    @login_required
    def stock_search_api():
        from services.market_data_service import MarketDataError, search_twelve_data

        search_term = request.args.get("q", "").strip()
        if not search_term:
            return jsonify({"results": [], "message": "Enter a company name or ticker symbol."})
        if len(search_term) > 100:
            return jsonify({"results": [], "message": "Search text must be 100 characters or fewer."})
        try:
            results = search_twelve_data(
                search_term,
                api_key=app.config["TWELVE_DATA_API_KEY"],
            )
        except ValueError as exc:
            return jsonify({"results": [], "message": str(exc)})
        except MarketDataError as exc:
            return jsonify({"results": [], "message": str(exc)})
        if not results:
            return jsonify({"results": [], "message": "No verified securities found."})
        return jsonify({"results": results, "message": None})

    @app.post("/stocks/add")
    @login_required
    def add_stock():
        from services.database import get_db_connection
        from services.market_data_service import (
            MarketDataError,
            normalize_provider_symbol,
            search_twelve_data,
        )
        from services.stock_service import create_stock, normalize_symbol

        symbol = normalize_symbol(request.form.get("symbol", ""))
        company_name = request.form.get("company_name", "").strip()
        exchange_name = request.form.get("exchange_name", "").strip().upper()

        if (
            not symbol
            or not company_name
            or not exchange_name
            or len(symbol) > 20
            or len(company_name) > 255
            or len(exchange_name) > 100
        ):
            flash("Enter a valid symbol, company name, and exchange.", "danger")
            return redirect(url_for("stock_explorer"))
        try:
            symbol = normalize_provider_symbol(symbol)
        except ValueError as exc:
            flash(str(exc), "danger")
            return redirect(url_for("stock_explorer"))

        # Re-verify the selected provider record instead of trusting browser fields.
        try:
            provider_results = search_twelve_data(
                symbol,
                api_key=app.config["TWELVE_DATA_API_KEY"],
            )
        except (ValueError, MarketDataError) as exc:
            flash(str(exc), "danger")
            return redirect(url_for("stock_explorer"))

        selected = next(
            (
                item
                for item in provider_results
                if item["symbol"] == symbol
                and item["company_name"].lower() == company_name.lower()
                and item["exchange_name"].lower() == exchange_name.lower()
            ),
            None,
        )
        if selected is None:
            flash("That security could not be verified with the market-data provider.", "danger")
            return redirect(url_for("stock_explorer"))

        connection = get_db_connection()
        try:
            if create_stock(
                connection,
                selected["symbol"],
                selected["company_name"],
                selected["exchange_name"],
            ):
                flash(f"{symbol} was added to the stock database.", "success")
            else:
                flash(f"{symbol} already exists in the stock database.", "warning")
        finally:
            connection.close()
        return redirect(url_for("transactions"))

    @app.get("/watchlist")
    @login_required
    def watchlist():
        from services.database import get_db_connection
        from services.market_data_service import (
            MarketDataError,
            get_twelve_data_quotes,
        )
        from services.stock_service import get_user_watchlist

        watchlist_error = None
        try:
            connection = get_db_connection()
            try:
                entries = get_user_watchlist(connection, session["user_id"])
            finally:
                connection.close()
        except (RuntimeError, Error) as exc:
            app.logger.error("Watchlist database query failed: %s", exc)
            entries = []
            watchlist_error = "Watchlist data is temporarily unavailable. Please try again."

        entries = list(entries)
        search_term = request.args.get("q", "").strip().lower()
        sort_by = request.args.get("sort", "symbol").lower()
        if len(search_term) > 100:
            flash("Filter text must be 100 characters or fewer.", "danger")
            search_term = ""

        if search_term:
            entries = [
                entry for entry in entries
                if search_term in entry["symbol"].lower()
                or search_term in entry["company_name"].lower()
            ]

        try:
            quote_map = get_twelve_data_quotes(
                [entry["symbol"] for entry in entries],
                api_key=app.config["TWELVE_DATA_API_KEY"],
            )
        except (MarketDataError, KeyError, TypeError, ValueError, OSError, TimeoutError) as exc:
            app.logger.warning("Watchlist market-data request failed safely")
            quote_map = {}
            watchlist_error = "Market prices are temporarily unavailable."
        for entry in entries:
            quote = quote_map.get(entry["symbol"], {"status": "missing", "message": "No reliable quote supplied"})
            entry["quote"] = quote

        if sort_by == "price":
            entries.sort(
                key=lambda entry: (
                    entry["quote"].get("price") is None,
                    -(entry["quote"].get("price") or 0),
                    entry["symbol"],
                ),
            )
        elif sort_by == "change":
            entries.sort(
                key=lambda entry: (
                    entry["quote"].get("percent_change") is None,
                    -(entry["quote"].get("percent_change") or 0),
                    entry["symbol"],
                ),
            )
        else:
            sort_by = "symbol"
            entries.sort(key=lambda entry: entry["symbol"])

        return render_template(
            "watchlist.html",
            entries=entries,
            search_term=search_term,
            sort_by=sort_by,
            watchlist_error=watchlist_error,
        )

    @app.post("/watchlist/add/<int:stock_id>")
    @login_required
    def add_watchlist(stock_id: int):
        from services.database import get_db_connection
        from services.stock_service import add_to_watchlist, find_stock_by_id

        if stock_id <= 0:
            flash("That stock ID is invalid.", "danger")
            return redirect(url_for("stock_explorer"))
        connection = get_db_connection()
        try:
            stock = find_stock_by_id(connection, stock_id)
            if stock is None:
                flash("That stock could not be found.", "danger")
            elif add_to_watchlist(connection, session["user_id"], stock_id):
                flash(f"{stock['symbol']} was added to your watchlist.", "success")
            else:
                flash(f"{stock['symbol']} is already on your watchlist.", "warning")
        finally:
            connection.close()
        return redirect(url_for("stock_explorer"))

    @app.post("/watchlist/remove/<int:stock_id>")
    @login_required
    def remove_watchlist(stock_id: int):
        from services.database import get_db_connection
        from services.stock_service import remove_from_watchlist

        if stock_id <= 0:
            flash("That stock ID is invalid.", "danger")
            return redirect(url_for("watchlist"))
        connection = get_db_connection()
        try:
            removed = remove_from_watchlist(
                connection,
                session["user_id"],
                stock_id,
            )
        finally:
            connection.close()
        if removed:
            flash("Stock removed from your watchlist.", "success")
        else:
            flash("That stock was not in your watchlist.", "warning")
        return redirect(url_for("watchlist"))

    @app.cli.command("test-db")
    def test_db():
        """Check the configured MySQL connection."""
        from services.database import test_database_connection

        try:
            if test_database_connection():
                click.echo("MySQL connection successful.")
            else:
                raise click.ClickException(
                    "MySQL responded, but the connection test query failed."
                )
        except RuntimeError as exc:
            raise click.ClickException(str(exc)) from exc

    return app


app = create_app()


if __name__ == "__main__":
    debug = os.getenv("FLASK_DEBUG", "0").lower() in {"1", "true", "yes"}
    app.run(debug=debug)
