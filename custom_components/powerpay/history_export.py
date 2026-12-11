"""Read PowerPay history and export selected fields to a local ZIP."""

from __future__ import annotations

import csv
import json
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from io import StringIO
from math import isfinite
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import ZIP_DEFLATED, ZipFile

from .api import PowerPayConnectionError

_TARIFF = re.compile(
    r"(?:pris\s*(?:per|pr\.?)\s*kwh|price\s*(?:per|/)\s*kwh)"
    r"\s*[:=]?\s*(\d+(?:[.,]\d+)?)\s*(NOK|SEK|DKK|EUR|kr)\b",
    re.IGNORECASE,
)
_TRANSACTION_TYPES = ("charge", "charge_py", "application_fee", "transfer", "refund")


@dataclass
class PowerPayExport:
    """Account rows and the reason each pagination run ended."""

    sessions: list[dict]
    payments: list[dict]
    paging: dict[str, str]


def _object(value):
    return value if isinstance(value, dict) else {}


def _objects(value):
    if isinstance(value, dict):
        return [value]
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _decimal(value):
    if type(value) in (int, float) and isfinite(value):
        return Decimal(str(value))
    return None


def _money(value):
    amount = _decimal(value)
    return amount / 100 if amount is not None else None


def _date(value):
    stamp = _decimal(value)
    if stamp is None or stamp <= 0:
        return None
    # Session and payment timestamps are milliseconds; Stripe also uses seconds.
    if stamp >= 100_000_000_000:
        stamp /= 1000
    try:
        return datetime.fromtimestamp(float(stamp), UTC).isoformat(timespec="seconds")
    except (OSError, OverflowError, ValueError):
        return None


def _reference(value):
    return sha256(value.encode()).hexdigest()[:20] if isinstance(value, str) and value else None


def _safe_cell(value):
    if isinstance(value, str) and (
        value.lstrip().startswith(("=", "+", "-", "@")) or value.startswith(("\t", "\r", "\n"))
    ):
        return "'" + value
    return value


def _tariffs(price_set):
    model = price_set.get("model_string")
    return " / ".join(
        dict.fromkeys(
            f"{price.replace(',', '.')} {currency.upper()}"
            for price, currency in _TARIFF.findall(model if isinstance(model, str) else "")
        )
    )


def _read_page(data):
    if isinstance(data, dict) and data.get("success") is not False:
        data = data.get("data")
    if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
        raise PowerPayConnectionError("Unexpected PowerPay history response")
    return data


async def _fetch_pages(client, endpoint, id_field):
    requested_limit = 1000
    try:
        rows = _read_page(
            await client.async_server_action(
                "python", endpoint, query_params={"limit": str(requested_limit)}
            )
        )
    except PowerPayConnectionError:
        requested_limit = 100
        rows = _read_page(
            await client.async_server_action(
                "python", endpoint, query_params={"limit": str(requested_limit)}, _retry=False
            )
        )
    found = {}
    offset = 0
    for _ in range(100):
        if not rows:
            return list(found.values()), "end_of_history"
        previous = len(found)
        for row in rows:
            key = row.get(id_field)
            if not isinstance(key, str) or not key:
                key = sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()
            found.setdefault(key, row)
        if len(found) == previous:
            return list(found.values()), "offset_ignored_or_repeated_page"
        offset += len(rows)
        try:
            rows = _read_page(
                await client.async_server_action(
                    "python",
                    endpoint,
                    query_params={"limit": str(requested_limit), "offset": str(offset)},
                    _retry=False,
                )
            )
        except PowerPayConnectionError:
            return list(found.values()), "next_page_unavailable"
    return list(found.values()), "page_limit_reached" if rows else "end_of_history"


async def async_fetch_history(client):
    """Fetch the account history without changing anything in PowerPay."""
    sessions, sessions_end = await _fetch_pages(client, "session/history", "session_id")
    payments, payments_end = await _fetch_pages(client, "purchases", "purchase_id")
    return PowerPayExport(
        [row for row in sessions if row.get("archived") is not False],
        payments,
        {"sessions": sessions_end, "payments": payments_end},
    )


def _write_csv(archive, name, columns, rows):
    output = StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(columns)
    writer.writerows(map(_safe_cell, row) for row in rows)
    archive.writestr(name + ".csv", output.getvalue().encode("utf-8-sig"))


def _write_sessions(archive, sessions):
    totals, lines, periods = [], [], []
    for session in sessions:
        ref = _reference(session.get("session_id"))
        device = _object(session.get("device_details"))
        price_set = _object(session.get("price_set"))
        basis = _object(session.get("price_basis"))
        total = _object(basis.get("total_amount"))
        start = _decimal(session.get("start_energy"))
        end = _decimal(session.get("end_energy"))
        duration = _decimal(session.get("duration"))
        totals.append(
            (
                ref,
                _date(session.get("start_ts")),
                duration / 1000 if duration is not None else None,
                device.get("site_name") or session.get("site_name"),
                device.get("name"),
                session.get("outlet_index"),
                (end - start) / 1000
                if (start is not None and end is not None and 0 <= start <= end)
                else None,
                _tariffs(price_set),
                _money(total.get("value")),
                _money(_object(basis.get("due_amount")).get("value")),
                _money(session.get("captured_amount_value")),
                total.get("currency") or price_set.get("currency"),
            )
        )
        for line in _objects(_object(basis.get("receipt")).get("lines")):
            lines.append(
                (
                    ref,
                    _date(line.get("period_start")),
                    _date(line.get("period_end")),
                    _decimal(line.get("quantity")),
                    _decimal(line.get("unit_price")),
                    _decimal(line.get("amount")),
                    line.get("currency") or total.get("currency") or price_set.get("currency"),
                )
            )
        for period in _objects(basis.get("price_sets")):
            period_price = _object(period.get("price_set"))
            periods.append(
                (
                    ref,
                    _date(period.get("period_start") or period.get("start_ts")),
                    _date(period.get("period_end") or period.get("end_ts")),
                    _date(period_price.get("created")),
                    _tariffs(period_price),
                    period_price.get("currency"),
                )
            )
    _write_csv(
        archive,
        "sessions",
        (
            "session_ref",
            "start_utc",
            "duration_seconds",
            "site",
            "outlet_device",
            "outlet_index",
            "metered_kwh",
            "stated_tariff_per_kwh",
            "session_total",
            "session_due",
            "session_captured",
            "currency",
        ),
        totals,
    )
    _write_csv(
        archive,
        "session_lines",
        (
            "session_ref",
            "period_start_utc",
            "period_end_utc",
            "quantity",
            "unit_price",
            "amount",
            "currency",
        ),
        lines,
    )
    _write_csv(
        archive,
        "tariff_periods",
        (
            "session_ref",
            "period_start_utc",
            "period_end_utc",
            "price_set_created_utc",
            "stated_tariff_per_kwh",
            "currency",
        ),
        periods,
    )


def _write_payments(archive, payments):
    totals, lines, transactions = [], [], []
    for payment in payments:
        event = _object(payment.get("payment_event"))
        metadata = _object(event.get("metadata"))
        stripe = _object(metadata.get("stripe_details"))
        invoice = _object(payment.get("invoice"))
        stripe = stripe or _object(_object(invoice.get("metadata")).get("stripe_details"))
        currency = payment.get("currency") or invoice.get("currency")
        session_ref = _reference(
            metadata.get("session_id") or _object(invoice.get("metadata")).get("session_id")
        )
        ref = _reference(
            payment.get("purchase_id") or event.get("payment_event_id") or event.get("event_id")
        )
        if not ref:
            ref = sha256(json.dumps(payment, sort_keys=True).encode()).hexdigest()[:20]
        subtotal = Decimal(0)
        complete = True
        line_count = 0
        total = _money(stripe.get("total"))
        for order in _objects(payment.get("order_lines")):
            order_tariff = _tariffs(_object(order.get("price_set")))
            for item in _objects(order.get("payment_details")):
                line_count += 1
                price = _object(item.get("price"))
                quantity = _decimal(item.get("quantity"))
                unit = _money(price.get("value"))
                amount = quantity * unit if quantity is not None and unit is not None else None
                item_currency = price.get("currency") or item.get("currency") or currency
                if amount is None or (
                    isinstance(item_currency, str)
                    and isinstance(currency, str)
                    and item_currency.upper() != currency.upper()
                ):
                    complete = False
                else:
                    subtotal += amount
                lines.append(
                    (
                        ref,
                        session_ref,
                        _date(item.get("period_start")),
                        _date(item.get("period_end")),
                        _date(item.get("created")),
                        order_tariff,
                        quantity,
                        unit,
                        amount,
                        item_currency,
                    )
                )
        calculated = subtotal if complete and line_count else None
        totals.append(
            (
                ref,
                session_ref,
                _date(event.get("event_ts") or invoice.get("created")),
                _date(event.get("period_start")),
                _date(event.get("period_end")),
                stripe.get("invoice_status"),
                total,
                _money(stripe.get("amount_paid")),
                calculated,
                total - calculated if total is not None and calculated is not None else None,
                currency,
            )
        )
        observed_transactions = _object(stripe.get("transactions"))
        for kind in _TRANSACTION_TYPES:
            for transaction in _objects(observed_transactions.get(kind)):
                txn = _object(transaction.get("txn"))
                amount = _money(txn.get("amount", transaction.get("amount")))
                status = txn.get("status") or transaction.get("status")
                transactions.append(
                    (
                        ref,
                        session_ref,
                        kind,
                        _date(txn.get("created") or transaction.get("created")),
                        status,
                        amount,
                        txn.get("currency") or transaction.get("currency") or currency,
                    )
                )
    _write_csv(
        archive,
        "payments",
        (
            "payment_ref",
            "session_ref",
            "payment_utc",
            "period_start_utc",
            "period_end_utc",
            "invoice_status",
            "invoice_total",
            "paid",
            "calculated_from_lines",
            "invoice_minus_lines",
            "currency",
        ),
        totals,
    )
    _write_csv(
        archive,
        "payment_lines",
        (
            "payment_ref",
            "session_ref",
            "period_start_utc",
            "period_end_utc",
            "line_created_utc",
            "stated_tariff_per_kwh",
            "quantity",
            "unit_price",
            "amount",
            "currency",
        ),
        lines,
    )
    _write_csv(
        archive,
        "transactions",
        (
            "payment_ref",
            "session_ref",
            "transaction_type",
            "created_utc",
            "status",
            "amount",
            "currency",
        ),
        transactions,
    )


def write_history_archive(directory, history):
    """Write through a private temporary file and publish atomically."""
    directory = Path(directory)
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink() or directory.stat().st_mode & 0o077:
        raise OSError("PowerPay export directory must be private")
    timestamp = datetime.now(UTC)
    target = directory / f"powerpay-{timestamp:%Y%m%dT%H%M%S%fZ}.zip"
    with NamedTemporaryFile(dir=directory, suffix=".tmp", delete=False) as handle:
        temp = Path(handle.name)
    try:
        with ZipFile(temp, "w", ZIP_DEFLATED) as archive:
            _write_sessions(archive, history.sessions)
            _write_payments(archive, history.payments)
            archive.writestr(
                "export.json",
                json.dumps(
                    {
                        "exported_utc": timestamp.isoformat(),
                        "sessions": len(history.sessions),
                        "payments": len(history.payments),
                        "pagination": history.paging,
                        "notes": [
                            "An ignored offset does not establish that the export covers all history.",
                            "Transaction entries can represent multiple views of the same payment and must not be summed.",
                            "Blank cells mean the field was not provided by PowerPay.",
                        ],
                    },
                    indent=2,
                ),
            )
        os.link(temp, target)
    finally:
        temp.unlink(missing_ok=True)
    return target
