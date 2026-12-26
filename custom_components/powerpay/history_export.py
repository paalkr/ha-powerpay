"""Export the account's PowerPay session and payment history to a ZIP of CSV files.

Read-only towards PowerPay. Units as the API reports them: whole-number amounts
(captured, totals, purchase sums) are in øre and are written in kroner; receipt
lines are already in kroner; meter readings are in Wh and are written in kWh.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import tempfile
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .api import PowerPayApiClient

_LOGGER = logging.getLogger(__name__)

HISTORY_PAGE_SIZE = 100
HISTORY_MAX_PAGES = 100  # 10 000 sessions


@dataclass
class PowerPayHistory:
    """Everything the export writes, as PowerPay returned it."""

    sessions: list[dict] = field(default_factory=list)
    payments: list[dict] = field(default_factory=list)
    # False if the session history could have more pages than were read.
    sessions_complete: bool = True


async def async_fetch_history(client: PowerPayApiClient) -> PowerPayHistory:
    """Read the full session history (paged) and all purchases.

    The session history honours limit/offset. Purchases ignore both and always
    return the full list (checked against the live API 2026-12-26).
    """
    history = PowerPayHistory()
    seen: set[str] = set()
    for page in range(HISTORY_MAX_PAGES):
        rows = await client.async_server_action(
            api_name="python",
            endpoint="session/history",
            query_params={
                "limit": str(HISTORY_PAGE_SIZE),
                "offset": str(page * HISTORY_PAGE_SIZE),
            },
        )
        rows = [r for r in rows or [] if isinstance(r, dict)]
        new = [r for r in rows if r.get("session_id") not in seen]
        seen.update(r.get("session_id") for r in new)
        history.sessions.extend(new)
        if len(rows) < HISTORY_PAGE_SIZE or not new:
            break
    else:
        history.sessions_complete = False

    purchases = await client.async_server_action(api_name="python", endpoint="purchases")
    history.payments = [p for p in purchases or [] if isinstance(p, dict)]
    _LOGGER.debug(
        "Fetched %d sessions and %d payments for export",
        len(history.sessions),
        len(history.payments),
    )
    return history


# ---- Row building ----


def _get(data: Any, *path: str) -> Any:
    """Walk nested dicts; None as soon as a step is missing or not a dict."""
    for key in path:
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _ore_to_kr(value: Any) -> float | None:
    number = _number(value)
    return round(number / 100, 2) if number is not None else None


def _time(value: Any, tz: tzinfo) -> str | None:
    """Epoch milliseconds to ISO 8601 in the given time zone."""
    number = _number(value)
    if not number or number <= 0:
        return None
    try:
        return datetime.fromtimestamp(number / 1000, tz).isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return None


def session_rows(sessions: list[dict], tz: tzinfo) -> list[dict]:
    """One row per session."""
    rows = []
    for s in sessions:
        start_wh, end_wh = _number(s.get("start_energy")), _number(s.get("end_energy"))
        energy = (
            round((end_wh - start_wh) / 1000, 3)
            if start_wh is not None and end_wh is not None and end_wh >= start_wh
            else None
        )
        start, duration = _number(s.get("start_ts")), _number(s.get("duration"))
        rows.append(
            {
                "session_id": s.get("session_id"),
                "site": s.get("site_name"),
                "outlet": s.get("outlet_label") or s.get("outlet_index"),
                "device_id": s.get("device_id"),
                "start": _time(start, tz),
                "end": _time(start + duration, tz) if start and duration else None,
                "duration_hours": round(duration / 3_600_000, 2) if duration else None,
                "energy_kwh": energy,
                "total": _ore_to_kr(_get(s, "price_basis", "total_amount", "value")),
                "captured": _ore_to_kr(s.get("captured_amount_value")),
                "due": _ore_to_kr(_get(s, "price_basis", "due_amount", "value")),
                "currency": _get(s, "price_basis", "total_amount", "currency")
                or _get(s, "price_set", "currency"),
                "price_model": _get(s, "price_set", "model_string"),
            }
        )
    return rows


def session_line_rows(sessions: list[dict], tz: tzinfo) -> list[dict]:
    """The receipt lines of each session: quantity and price per tariff period."""
    rows = []
    for s in sessions:
        currency = _get(s, "price_basis", "total_amount", "currency")
        for line in _get(s, "price_basis", "receipt", "lines") or []:
            if not isinstance(line, dict):
                continue
            rows.append(
                {
                    "session_id": s.get("session_id"),
                    "period_start": _time(line.get("period_start"), tz),
                    "period_end": _time(line.get("period_end"), tz),
                    "description": line.get("description"),
                    "quantity": _number(line.get("quantity")),
                    "unit_price": _number(line.get("unit_price")),
                    "amount": _number(line.get("amount")),
                    "tax_amount": _number(line.get("tax_amount")),
                    "captured": line.get("captured"),
                    "information_only": line.get("information_only"),
                    "currency": currency,
                }
            )
    return rows


def payment_rows(payments: list[dict], tz: tzinfo) -> list[dict]:
    """One row per purchase (payment), linked to its session when there is one."""
    rows = []
    for p in payments:
        invoice = p.get("invoice") if isinstance(p.get("invoice"), dict) else {}
        stripe = _get(invoice, "metadata", "stripe_details") or {}
        products = [
            _get(line, "product", "name")
            for line in p.get("order_lines") or []
            if _get(line, "product", "name")
        ]
        rows.append(
            {
                "invoice_id": invoice.get("invoice_id"),
                "invoice_number": stripe.get("invoice_number"),
                "session_id": _get(invoice, "metadata", "session_id")
                or _get(p, "payment_event", "metadata", "session_id"),
                "date": _time(_get(p, "payment_event", "event_ts") or invoice.get("created"), tz),
                "period_start": _time(p.get("period_start"), tz),
                "period_end": _time(p.get("period_end"), tz),
                "site": p.get("site_name"),
                "seller": p.get("owner_name"),
                "products": "; ".join(dict.fromkeys(products)),
                "amount": _ore_to_kr(p.get("sum_amount")),
                "tax": _ore_to_kr(p.get("sum_tax_amount")),
                "paid": _ore_to_kr(stripe.get("amount_paid")),
                "status": stripe.get("invoice_status") or invoice.get("invoice_status_code"),
                "currency": p.get("currency") or invoice.get("currency"),
                "receipt_url": _get(invoice, "metadata", "external_receipt_url"),
            }
        )
    return rows


# ---- Writing ----


def _safe_cell(value: Any) -> Any:
    """Stop spreadsheet apps from running cell text as a formula."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def _csv(rows: list[dict], columns: list[str]) -> bytes:
    out = io.StringIO(newline="")
    writer = csv.DictWriter(out, fieldnames=columns, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({k: _safe_cell(v) for k, v in row.items()})
    # BOM so Excel opens UTF-8 (æøå) correctly
    return out.getvalue().encode("utf-8-sig")


def write_history_archive(directory: str | Path, history: PowerPayHistory, tz: tzinfo) -> Path:
    """Write the export ZIP into directory and return its path.

    Runs in the executor (blocking file I/O). The directory is created
    readable by the owner only; the file appears complete or not at all.
    """
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    now = datetime.now(UTC)
    target = directory / f"powerpay-{now.astimezone(tz):%Y%m%d-%H%M%S}.zip"

    tables = {
        "sessions.csv": session_rows(history.sessions, tz),
        "session_lines.csv": session_line_rows(history.sessions, tz),
        "payments.csv": payment_rows(history.payments, tz),
    }
    columns = {
        "sessions.csv": list(session_rows([{}], tz)[0]),
        "session_lines.csv": [
            "session_id",
            "period_start",
            "period_end",
            "description",
            "quantity",
            "unit_price",
            "amount",
            "tax_amount",
            "captured",
            "information_only",
            "currency",
        ],
        "payments.csv": list(payment_rows([{}], tz)[0]),
    }
    summary = {
        "exported": now.astimezone(tz).isoformat(timespec="seconds"),
        "sessions": len(history.sessions),
        "session_history_complete": history.sessions_complete,
        "payments": len(history.payments),
        "notes": [
            "Amounts are in kroner (or the currency column), times in Home Assistant's time zone.",
            "energy_kwh is the meter difference for the session.",
            "Empty cells mean PowerPay did not report the value.",
        ],
    }

    fd, tmp_name = tempfile.mkstemp(dir=directory, suffix=".tmp")
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, rows in tables.items():
                archive.writestr(name, _csv(rows, columns[name]))
            archive.writestr("export.json", json.dumps(summary, indent=2, ensure_ascii=False))
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    return target
