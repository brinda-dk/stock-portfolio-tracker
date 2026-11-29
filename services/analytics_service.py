import csv
import io
import math
from datetime import date, datetime
from collections import defaultdict
from decimal import Decimal, InvalidOperation

from mysql.connector import IntegrityError, MySQLConnection


def calculate_sma(prices, period: int):
    """Return date/value pairs for a simple moving average over valid closes."""
    if period <= 0:
        raise ValueError("SMA period must be positive.")
    ordered = []
    for item in prices:
        if item.get("price_date") is None or item.get("close_price") is None:
            continue
        close_price = Decimal(str(item["close_price"]))
        if close_price.is_finite() and close_price >= 0:
            ordered.append({
                "price_date": item["price_date"],
                "close_price": close_price,
            })
    ordered.sort(key=lambda item: item["price_date"])
    result = []
    for index in range(period - 1, len(ordered)):
        window = ordered[index - period + 1 : index + 1]
        result.append(
            {
                "price_date": ordered[index]["price_date"],
                "value": sum((item["close_price"] for item in window), Decimal("0"))
                / period,
            }
        )
    return result


def prepare_chart_data(prices):
    """Prepare chronologically ordered close, SMA20, and SMA50 chart series."""
    ordered = sorted(prices, key=lambda item: item["price_date"])
    sma20 = {item["price_date"]: item["value"] for item in calculate_sma(ordered, 20)}
    sma50 = {item["price_date"]: item["value"] for item in calculate_sma(ordered, 50)}
    return {
        "labels": [item["price_date"].isoformat() for item in ordered],
        "close": [float(item["close_price"]) for item in ordered],
        "sma20": [float(sma20[item["price_date"]]) if item["price_date"] in sma20 else None for item in ordered],
        "sma50": [float(sma50[item["price_date"]]) if item["price_date"] in sma50 else None for item in ordered],
    }


def prepare_analytics_chart_data(holdings, historical_by_stock):
    """Build normalized historical close series for stocks with usable history."""
    indexed_series = {}
    all_dates = set()
    for holding in holdings:
        observations = historical_by_stock.get(holding["stock_id"], [])
        valid = []
        for observation in observations:
            price_date = observation.get("price_date")
            close_price = observation.get("close_price")
            if price_date is None or close_price is None:
                continue
            try:
                close_price = Decimal(str(close_price))
            except (InvalidOperation, TypeError, ValueError):
                continue
            if close_price.is_finite() and close_price > 0:
                valid.append((price_date, close_price))
        valid.sort(key=lambda item: item[0])
        if len(valid) < 2:
            continue

        baseline = valid[0][1]
        indexed_series[holding["symbol"]] = {
            price_date: close_price / baseline * Decimal("100")
            for price_date, close_price in valid
        }
        all_dates.update(price_date for price_date, _ in valid)

    labels = sorted(all_dates)
    return {
        "labels": [price_date.isoformat() for price_date in labels],
        "datasets": [
            {
                "label": symbol,
                "data": [
                    float(values[price_date]) if price_date in values else None
                    for price_date in labels
                ],
            }
            for symbol, values in indexed_series.items()
        ],
    }


def prepare_portfolio_performance_data(transactions, historical_by_stock):
    """Build separate historical portfolio charts for each currency."""
    empty = {
        "charts": [],
        "message": None,
    }

    if not transactions:
        return {
            **empty,
            "message": "Record transactions to begin building portfolio performance.",
        }

    grouped_transactions = defaultdict(list)
    unknown_currency = False

    for index, transaction in enumerate(transactions):
        transaction_date = transaction.get("transaction_date")

        if isinstance(transaction_date, str):
            try:
                transaction_date = date.fromisoformat(transaction_date)
            except ValueError:
                transaction_date = None

        transaction_type = transaction.get("transaction_type")
        stock_id = transaction.get("stock_id")

        try:
            quantity = Decimal(str(transaction.get("quantity")))
        except (InvalidOperation, TypeError, ValueError):
            quantity = None

        if (
            transaction_date is None
            or not isinstance(transaction_date, date)
            or isinstance(transaction_date, datetime)
            or not isinstance(stock_id, int)
            or isinstance(stock_id, bool)
            or stock_id <= 0
            or transaction_type not in {"BUY", "SELL"}
            or quantity is None
            or not quantity.is_finite()
            or quantity <= 0
        ):
            return {
                **empty,
                "message": (
                    "Portfolio performance cannot be reconstructed because "
                    "a transaction contains invalid data."
                ),
            }

        currency = str(transaction.get("currency") or "").strip().upper()

        if not currency:
            unknown_currency = True
            continue

        transaction_id = transaction.get("transaction_id")

        grouped_transactions[currency].append(
            (
                transaction_date,
                transaction_id if isinstance(transaction_id, int) else index,
                stock_id,
                transaction_type,
                quantity,
            )
        )

    charts = []

    for currency, currency_transactions in grouped_transactions.items():
        currency_transactions.sort(key=lambda item: (item[0], item[1]))

        stock_ids = {item[2] for item in currency_transactions}
        prices_by_stock = {}
        all_dates = set()

        for stock_id in stock_ids:
            prices = {}

            for observation in historical_by_stock.get(stock_id, []):
                price_date = observation.get("price_date")

                if isinstance(price_date, str):
                    try:
                        price_date = date.fromisoformat(price_date)
                    except ValueError:
                        price_date = None

                try:
                    close_price = Decimal(
                        str(observation.get("close_price"))
                    )
                except (InvalidOperation, TypeError, ValueError):
                    continue

                if (
                    isinstance(price_date, date)
                    and not isinstance(price_date, datetime)
                    and close_price.is_finite()
                    and close_price > 0
                ):
                    prices[price_date] = close_price
                    all_dates.add(price_date)

            prices_by_stock[stock_id] = prices

        chart = {
            "currency": currency,
            "labels": [],
            "datasets": [],
            "message": None,
        }

        if not all_dates:
            chart["message"] = (
                f"No historical closing prices are stored for the "
                f"{currency} holdings."
            )
            charts.append(chart)
            continue

        zero = Decimal("0")
        quantities = defaultdict(lambda: zero)
        transaction_index = 0
        labels = []
        values = []
        invalid_ledger = False

        for price_date in sorted(all_dates):
            while (
                transaction_index < len(currency_transactions)
                and currency_transactions[transaction_index][0] <= price_date
            ):
                (
                    _,
                    _,
                    stock_id,
                    transaction_type,
                    quantity,
                ) = currency_transactions[transaction_index]

                if transaction_type == "BUY":
                    quantities[stock_id] += quantity
                elif quantity > quantities[stock_id]:
                    invalid_ledger = True
                    break
                else:
                    quantities[stock_id] -= quantity

                transaction_index += 1

            if invalid_ledger:
                break

            open_positions = {
                stock_id: quantity
                for stock_id, quantity in quantities.items()
                if quantity > 0
            }

            if not open_positions:
                continue

            labels.append(price_date.isoformat())

            if any(
                price_date not in prices_by_stock.get(stock_id, {})
                for stock_id in open_positions
            ):
                values.append(None)
                continue

            portfolio_value = sum(
                (
                    quantity * prices_by_stock[stock_id][price_date]
                    for stock_id, quantity in open_positions.items()
                ),
                zero,
            )

            values.append(float(portfolio_value))

        if invalid_ledger:
            chart["message"] = (
                "The transaction history contains a sale before "
                "sufficient purchases."
            )
            charts.append(chart)
            continue

        complete_valuations = sum(value is not None for value in values)

        if complete_valuations < 2:
            chart["message"] = (
                f"Not enough complete {currency} portfolio valuations. "
                "Check whether historical prices cover your purchase dates "
                "and all your open holdings."
            )
            charts.append(chart)
            continue

        chart["labels"] = labels
        chart["datasets"] = [{
            "label": f"Portfolio value ({currency})",
            "data": values,
        }]

        charts.append(chart)

    message = None

    if unknown_currency:
        message = (
            "Some transactions have an unknown currency and were excluded "
            "from the performance charts. Verify their exchange information."
        )

    if not charts and message is None:
        message = "No transactions with a recognized currency were found."

    return {
        "charts": charts,
        "message": message,
    }


def apply_market_quotes(holdings, quotes, valuation_currency="USD"):
    """Apply reliable provider quotes without combining unlike currencies."""
    updated = []
    for holding in holdings:
        item = dict(holding)
        quote = quotes.get(item["symbol"], {})
        currency = str(quote.get("currency") or "").strip().upper()
        if quote.get("status") == "available":
            if (
                currency != valuation_currency
                or item.get("currency") != currency
            ):
                item.update(
                    current_price=None,
                    price_date=None,
                    price_status="unsupported_currency",
                    price_currency=currency or None,
                    price_source=None,
                    market_value=None,
                    unrealized_profit_loss=None,
                    return_percentage=None,
                )
                item["total_profit_loss"] = item["realized_profit_loss"]
                updated.append(item)
                continue
            try:
                price = Decimal(str(quote["price"]))
            except (KeyError, InvalidOperation, TypeError, ValueError):
                price = None
            if price is not None and price.is_finite() and price > 0:
                quote_date = None
                quote_datetime = quote.get("datetime")
                if quote_datetime:
                    try:
                        quote_date = date.fromisoformat(str(quote_datetime)[:10])
                    except ValueError:
                        quote_date = None
                market_value = item["current_quantity"] * price
                unrealized = market_value - item["remaining_cost_basis"]
                item.update(
                    current_price=price,
                    price_date=quote_date,
                    price_status="available",
                    price_currency=currency,
                    price_source="provider",
                    market_value=market_value,
                    unrealized_profit_loss=unrealized,
                    return_percentage=(
                        unrealized / item["remaining_cost_basis"] * Decimal("100")
                        if item["remaining_cost_basis"] > 0
                        else None
                    ),
                )
                item["total_profit_loss"] = item["realized_profit_loss"] + unrealized
                updated.append(item)
                continue
        item["price_source"] = (
            "historical" if item.get("market_value") is not None else None
        )
        item["price_currency"] = (
            item.get("currency") if item.get("market_value") is not None else None
        )
        updated.append(item)
    return updated


def list_historical_prices(
    connection: MySQLConnection,
    stock_id: int,
    start_date: date | None = None,
    end_date: date | None = None,
):
    clauses = ["hp.stock_id = %s"]
    parameters = [stock_id]
    if start_date is not None:
        clauses.append("hp.price_date >= %s")
        parameters.append(start_date)
    if end_date is not None:
        clauses.append("hp.price_date <= %s")
        parameters.append(end_date)

    cursor = connection.cursor(dictionary=True)
    try:
        cursor.execute(
            f"""
            SELECT hp.price_id, hp.stock_id, s.symbol, s.company_name,
                   hp.price_date, hp.open_price, hp.high_price,
                   hp.low_price, hp.close_price, hp.volume
            FROM historical_prices AS hp
            INNER JOIN stocks AS s ON s.stock_id = hp.stock_id
            WHERE {' AND '.join(clauses)}
            ORDER BY hp.price_date
            """,
            tuple(parameters),
        )
        return cursor.fetchall()
    finally:
        cursor.close()


def list_historical_closes(connection: MySQLConnection, stock_ids):
    """Load stored closes for the requested stock IDs, never fabricating prices."""
    valid_ids = sorted(
        {int(stock_id) for stock_id in stock_ids if isinstance(stock_id, int) and stock_id > 0}
    )
    if not valid_ids:
        return {}
    placeholders = ",".join(["%s"] * len(valid_ids))
    cursor = connection.cursor(dictionary=True)
    try:
        cursor.execute(
            f"""
            SELECT stock_id, price_date, close_price
            FROM historical_prices
            WHERE stock_id IN ({placeholders})
            ORDER BY stock_id, price_date
            """,
            tuple(valid_ids),
        )
        grouped = defaultdict(list)
        for row in cursor.fetchall():
            grouped[row["stock_id"]].append(row)
        return dict(grouped)
    finally:
        cursor.close()


def upsert_historical_prices(connection: MySQLConnection, stock_id: int, rows):
    """Safely add provider history without replacing or deleting existing data."""
    if not isinstance(stock_id, int) or stock_id <= 0:
        raise ValueError("A valid stock ID is required.")
    if not isinstance(rows, list) or not rows:
        return 0

    cursor = None
    saved = 0
    try:
        connection.start_transaction()
        cursor = connection.cursor()
        for row in rows:
            cursor.execute(
                """
                INSERT INTO historical_prices (
                    stock_id, price_date, open_price, high_price,
                    low_price, close_price, volume
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    price_id = historical_prices.price_id
                """,
                (
                    stock_id,
                    row["price_date"],
                    row["open_price"],
                    row["high_price"],
                    row["low_price"],
                    row["close_price"],
                    row["volume"],
                ),
            )
            saved += cursor.rowcount > 0
        connection.commit()
        return saved
    except Exception:
        connection.rollback()
        raise
    finally:
        if cursor is not None:
            cursor.close()


def import_historical_csv(connection: MySQLConnection, file_bytes: bytes) -> int:
    """Validate and atomically import rows with the existing schema columns."""
    try:
        text = file_bytes.decode("utf-8-sig")
        rows = list(csv.DictReader(io.StringIO(text)))
    except (UnicodeDecodeError, csv.Error) as exc:
        raise ValueError("CSV must be valid UTF-8 with a header row.") from exc

    required = {
        "stock_id",
        "price_date",
        "open_price",
        "high_price",
        "low_price",
        "close_price",
        "volume",
    }
    if not rows or not required.issubset(rows[0].keys()):
        raise ValueError(
            "CSV headers must be: stock_id, price_date, open_price, "
            "high_price, low_price, close_price, volume."
        )

    parsed = []
    seen = set()
    for row_number, row in enumerate(rows, start=2):
        try:
            stock_id = int(row["stock_id"])
            price_date = date.fromisoformat(row["price_date"].strip())
            open_price = Decimal(row["open_price"])
            high_price = Decimal(row["high_price"])
            low_price = Decimal(row["low_price"])
            close_price = Decimal(row["close_price"])
            volume = int(row["volume"])
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ValueError(f"Invalid value on CSV row {row_number}.") from exc
        values = (open_price, high_price, low_price, close_price)
        if (
            stock_id <= 0
            or any(not value.is_finite() or value < 0 for value in values)
            or volume < 0
            or (stock_id, price_date) in seen
        ):
            raise ValueError(f"Invalid or duplicate record on CSV row {row_number}.")
        seen.add((stock_id, price_date))
        parsed.append(
            (stock_id, price_date, open_price, high_price, low_price, close_price, volume)
        )

    cursor = None
    try:
        connection.start_transaction()
        cursor = connection.cursor()
        for row in parsed:
            cursor.execute(
                """
                INSERT INTO historical_prices (
                    stock_id, price_date, open_price, high_price,
                    low_price, close_price, volume
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                row,
            )
        connection.commit()
        return len(parsed)
    except IntegrityError as exc:
        connection.rollback()
        raise ValueError(
            "Import rejected because a stock ID is invalid or a date already exists."
        ) from exc
    except Exception:
        connection.rollback()
        raise
    finally:
        if cursor is not None:
            cursor.close()


def portfolio_analytics(
    holdings,
    realized_profit_loss=None,
    transaction_currencies=None,
):
    currencies = {holding.get("currency") for holding in holdings}
    if transaction_currencies is not None:
        currencies.update(transaction_currencies)
    portfolio_currency = (
        next(iter(currencies))
        if currencies and None not in currencies and len(currencies) == 1
        else None
    )
    has_activity = bool(holdings) or bool(transaction_currencies)
    currency_consistent = not has_activity or portfolio_currency is not None
    total_invested = (
        sum(
            (holding["remaining_cost_basis"] for holding in holdings),
            Decimal("0"),
        )
        if currency_consistent
        else None
    )
    if currency_consistent:
        realized = (
            realized_profit_loss
            if realized_profit_loss is not None
            else sum(
                (holding["realized_profit_loss"] for holding in holdings),
                Decimal("0"),
            )
        )
    else:
        realized = None
    has_complete_prices = (
        bool(holdings)
        and portfolio_currency is not None
        and all(
            holding["market_value"] is not None
            and (holding.get("price_currency") or portfolio_currency)
            == portfolio_currency
            for holding in holdings
        )
    )
    current_value = (
        sum((holding["market_value"] for holding in holdings), Decimal("0"))
        if has_complete_prices
        else None
    )
    unrealized = (
        current_value - total_invested
        if current_value is not None and total_invested is not None
        else None
    )
    total_profit_loss = (
        realized + unrealized
        if realized is not None and unrealized is not None
        else None
    )
    return_percentage = (
        (total_profit_loss / total_invested) * Decimal("100")
        if total_invested and total_profit_loss is not None
        else None
    )
    return {
        "total_invested": total_invested,
        "current_value": current_value,
        "unrealized": unrealized,
        "realized": realized,
        "total_profit_loss": total_profit_loss,
        "return_percentage": return_percentage,
        "currency": portfolio_currency,
    }


def validate_risk_threshold(value, default, minimum=0.01, maximum=100.0):
    """Validate a percentage threshold and fall back to a documented default."""
    try:
        threshold = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal(str(default))
    if not threshold.is_finite() or threshold < Decimal(str(minimum)) or threshold > Decimal(str(maximum)):
        return Decimal(str(default))
    return threshold


def calculate_portfolio_risk(
    holdings,
    concentration_threshold=30,
    sector_threshold=50,
    drawdown_threshold=20,
    volatility_threshold=20,
    historical_by_stock=None,
):
    """
    Produce explanatory alerts from existing holdings and stored closes.

    Concentration uses available market value only. Sector data is unavailable
    until a sector field is supplied by the schema/provider; no sector is inferred.
    Historical drawdown is peak-to-trough percentage over the supplied closes.
    Volatility is annualized sample volatility of daily close-to-close returns.
    """
    concentration_threshold = validate_risk_threshold(concentration_threshold, 30)
    sector_threshold = validate_risk_threshold(sector_threshold, 50)
    drawdown_threshold = validate_risk_threshold(drawdown_threshold, 20)
    volatility_threshold = validate_risk_threshold(volatility_threshold, 20)
    historical_by_stock = historical_by_stock or {}

    alerts = []
    priced_candidates = [
        holding for holding in holdings
        if holding.get("market_value") is not None
        and Decimal(str(holding["market_value"])) > 0
    ]
    priced_currencies = {
        holding.get("price_currency") or holding.get("currency")
        for holding in priced_candidates
    }
    currency_consistent = (
        bool(priced_candidates)
        and None not in priced_currencies
        and len(priced_currencies) == 1
    )
    priced_holdings = priced_candidates if currency_consistent else []
    mixed_or_unknown_currency = bool(priced_candidates) and not currency_consistent
    total_market_value = sum(
        (Decimal(str(holding["market_value"])) for holding in priced_holdings),
        Decimal("0"),
    )

    if not holdings:
        return {
            "alerts": [{
                "severity": "Info",
                "category": "Portfolio",
                "title": "No holdings to assess",
                "message": "Record a buy transaction to begin portfolio risk monitoring.",
                "value": None,
                "threshold": None,
            }],
            "score": None,
            "priced_total": Decimal("0"),
            "concentration_threshold": concentration_threshold,
            "sector_threshold": sector_threshold,
            "drawdown_threshold": drawdown_threshold,
            "volatility_threshold": volatility_threshold,
            "sector_status": "unavailable",
        }

    unpriced = [
        holding for holding in holdings
        if holding.get("price_status", "missing") != "available"
    ]
    if unpriced:
        price_details = []
        for holding in unpriced:
            status = str(holding.get("price_status", "missing"))
            price_date = holding.get("price_date")
            timestamp = (
                price_date.isoformat()
                if hasattr(price_date, "isoformat")
                else str(price_date)
                if price_date
                else "timestamp unavailable"
            )
            price_details.append(
                f"{holding['symbol']} ({status}; last update: {timestamp})"
            )
        alerts.append({
            "severity": "High",
            "category": "Price data quality",
            "title": "Important prices are unavailable",
            "message": (
                f"{'; '.join(price_details)}. "
                "Allocation and portfolio-wide risk cannot be scored confidently."
            ),
            "value": None,
            "threshold": None,
        })

    if mixed_or_unknown_currency:
        alerts.append({
            "severity": "High",
            "category": "Price data quality",
            "title": "Portfolio currencies cannot be combined",
            "message": (
                "Some available holding values use different or unknown currencies. "
                "They are excluded from combined allocation and risk calculations."
            ),
            "value": None,
            "threshold": None,
        })

    if total_market_value <= 0:
        alerts.append({
            "severity": "High",
            "category": "Price data quality",
            "title": "No reliable portfolio market value",
            "message": (
                "The total market value is zero or unavailable. "
                "Concentration percentages are not calculated."
            ),
            "value": Decimal("0"),
            "threshold": None,
        })
    else:
        for holding in priced_holdings:
            market_value = Decimal(str(holding["market_value"]))
            allocation = (market_value / total_market_value) * Decimal("100")
            if allocation > concentration_threshold:
                alerts.append({
                    "severity": "Warning",
                    "category": "Portfolio concentration",
                    "title": f"{holding['symbol']} concentration",
                    "message": (
                        f"{holding['symbol']} represents {allocation:.2f}% of the "
                        f"reliably priced portfolio market value, above the "
                        f"{concentration_threshold:.2f}% threshold."
                    ),
                    "value": allocation,
                    "threshold": concentration_threshold,
                })

    sector_data_available = any(
        holding.get("sector") not in (None, "")
        for holding in holdings
    )
    if sector_data_available:
        sectors = defaultdict(Decimal)
        for holding in priced_holdings:
            sector = str(holding.get("sector", "")).strip()
            if sector:
                sectors[sector] += Decimal(str(holding["market_value"]))
        if total_market_value > 0:
            for sector, market_value in sectors.items():
                allocation = (market_value / total_market_value) * Decimal("100")
                if allocation > sector_threshold:
                    alerts.append({
                        "severity": "Warning",
                        "category": "Sector concentration",
                        "title": f"{sector} sector concentration",
                        "message": (
                            f"{sector} represents {allocation:.2f}% of the reliably "
                            f"priced portfolio, above the {sector_threshold:.2f}% threshold."
                        ),
                        "value": allocation,
                        "threshold": sector_threshold,
                    })
    else:
        alerts.append({
            "severity": "Info",
            "category": "Sector concentration",
            "title": "Sector data unavailable",
            "message": (
                "The current holdings schema does not contain reliable sector "
                "classification, so sector concentration is not estimated."
            ),
            "value": None,
            "threshold": sector_threshold,
        })

    for holding in holdings:
        observations = historical_by_stock.get(holding["stock_id"], [])
        valid_closes = []
        for observation in sorted(observations, key=lambda item: item["price_date"]):
            close = observation.get("close_price")
            if close is not None:
                decimal_close = Decimal(str(close))
                if decimal_close.is_finite() and decimal_close > 0:
                    valid_closes.append(decimal_close)
        if len(valid_closes) < 2:
            continue

        peak = valid_closes[0]
        max_drawdown = Decimal("0")
        for close in valid_closes:
            if close > peak:
                peak = close
            drawdown = ((peak - close) / peak) * Decimal("100")
            if drawdown > max_drawdown:
                max_drawdown = drawdown
        if max_drawdown >= drawdown_threshold:
            alerts.append({
                "severity": "Warning",
                "category": "Historical movement",
                "title": f"{holding['symbol']} historical drawdown",
                "message": (
                    f"{holding['symbol']} recorded a {max_drawdown:.2f}% maximum "
                    f"peak-to-trough drawdown over {len(valid_closes)} stored closes, "
                    f"meeting/exceeding the {drawdown_threshold:.2f}% threshold. "
                    "This is historical measurement, not a forecast."
                ),
                "value": max_drawdown,
                "threshold": drawdown_threshold,
            })

        returns = []
        for previous, current in zip(valid_closes, valid_closes[1:]):
            if previous > 0:
                returns.append(float((current - previous) / previous))
        if len(returns) >= 2:
            mean = sum(returns) / len(returns)
            variance = sum((value - mean) ** 2 for value in returns) / (len(returns) - 1)
            annualized = math.sqrt(max(variance, 0.0)) * math.sqrt(252) * 100
            annualized_decimal = Decimal(str(annualized))
            if annualized_decimal >= volatility_threshold:
                alerts.append({
                    "severity": "Warning",
                    "category": "Historical movement",
                    "title": f"{holding['symbol']} historical volatility",
                    "message": (
                        f"{holding['symbol']} has {annualized_decimal:.2f}% annualized "
                        f"sample volatility across {len(returns)} daily close-to-close "
                        f"returns, meeting/exceeding the {volatility_threshold:.2f}% threshold. "
                        "This is a historical observation, not a forecast."
                    ),
                    "value": annualized_decimal,
                    "threshold": volatility_threshold,
                })

    if not unpriced and total_market_value > 0:
        score = 0
        score += sum(
            3 for alert in alerts
            if alert["category"] == "Portfolio concentration"
        )
        score += sum(
            2 for alert in alerts
            if alert["category"] == "Sector concentration"
            and alert["severity"] != "Info"
        )
        score += sum(
            2 for alert in alerts
            if alert["category"] == "Historical movement"
        )
        score = min(score, 10)
    else:
        score = None

    if not alerts:
        alerts.append({
            "severity": "Info",
            "category": "Portfolio",
            "title": "No configured thresholds breached",
            "message": (
                "Current concentration and sufficient historical measurements "
                "remain below the configured thresholds."
            ),
            "value": None,
            "threshold": None,
        })

    return {
        "alerts": alerts,
        "score": score,
        "priced_total": total_market_value,
        "concentration_threshold": concentration_threshold,
        "sector_threshold": sector_threshold,
        "drawdown_threshold": drawdown_threshold,
        "volatility_threshold": volatility_threshold,
        "sector_status": "available" if sector_data_available else "unavailable",
    }
