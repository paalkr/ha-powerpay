"""Tests for the PowerPay history export."""

from __future__ import annotations

import csv
import io
import json
import zipfile
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from custom_components.powerpay.history_export import (
    HISTORY_PAGE_SIZE,
    PowerPayHistory,
    async_fetch_history,
    payment_rows,
    session_line_rows,
    session_rows,
    write_history_archive,
)

OSLO = ZoneInfo("Europe/Oslo")

SESSION = {
    "session_id": "sess-1",
    "site_name": "Test Harbor",
    "outlet_index": 3,
    "device_id": "dev-1",
    "start_ts": 1767225600000,  # 2026-01-01 00:00 UTC
    "duration": 7_200_000,  # 2 h
    "start_energy": 1000.0,
    "end_energy": 13500.0,
    "captured_amount_value": 2325,
    "price_basis": {
        "total_amount": {"value": 2325, "currency": "NOK"},
        "due_amount": {"value": 0, "currency": "NOK"},
        "receipt": {
            "lines": [
                {
                    "period_start": 1767225600000,
                    "period_end": 1767232800000,
                    "description": "=SUM(A1)",
                    "quantity": 12,
                    "unit_price": 1.86,
                    "amount": 22.32,
                    "tax_amount": 0.0,
                    "captured": True,
                    "information_only": False,
                }
            ]
        },
    },
    "price_set": {"currency": "NOK", "model_string": "Pris per kWh: 1,86 kr"},
}

PURCHASE = {
    "currency": "NOK",
    "site_name": "Test Harbor",
    "owner_name": "Test Båtforening",
    "sum_amount": 2325,
    "sum_tax_amount": 0,
    "period_start": 1767225600000,
    "period_end": 1767232800000,
    "payment_event": {"event_ts": 1767232900000, "metadata": {}},
    "order_lines": [{"product": {"name": "Standard elektrisitet"}}],
    "invoice": {
        "invoice_id": "inv-1",
        "metadata": {
            "session_id": "sess-1",
            "external_receipt_url": "https://example.invalid/receipt",
            "stripe_details": {
                "invoice_number": "A-1",
                "amount_paid": 2325,
                "invoice_status": "paid",
            },
        },
    },
}


def test_session_row_units_and_times():
    row = session_rows([SESSION], OSLO)[0]
    assert row["session_id"] == "sess-1"
    assert row["start"] == "2026-01-01T01:00:00+01:00"
    assert row["end"] == "2026-01-01T03:00:00+01:00"
    assert row["duration_hours"] == 2.0
    assert row["energy_kwh"] == 12.5
    assert row["total"] == 23.25
    assert row["captured"] == 23.25
    assert row["currency"] == "NOK"


def test_session_lines():
    rows = session_line_rows([SESSION], OSLO)
    assert len(rows) == 1
    assert rows[0]["amount"] == 22.32
    assert rows[0]["quantity"] == 12


def test_payment_row():
    row = payment_rows([PURCHASE], OSLO)[0]
    assert row["invoice_id"] == "inv-1"
    assert row["session_id"] == "sess-1"
    assert row["amount"] == 23.25
    assert row["paid"] == 23.25
    assert row["status"] == "paid"
    assert row["products"] == "Standard elektrisitet"
    assert row["receipt_url"] == "https://example.invalid/receipt"


def test_rows_tolerate_missing_fields():
    assert session_rows([{}], OSLO)[0]["energy_kwh"] is None
    assert session_line_rows([{}], OSLO) == []
    assert payment_rows([{"invoice": None}], OSLO)[0]["amount"] is None


@pytest.mark.asyncio
async def test_fetch_pages_through_history():
    """History is read page by page with offset; purchases in one call."""
    page1 = [{"session_id": f"s{i}"} for i in range(HISTORY_PAGE_SIZE)]
    page2 = [{"session_id": "last"}]
    client = AsyncMock()

    async def server_action(api_name, endpoint, query_params=None, **kwargs):
        if endpoint == "purchases":
            return [PURCHASE]
        offset = int(query_params["offset"])
        return page1 if offset == 0 else page2

    client.async_server_action = AsyncMock(side_effect=server_action)
    history = await async_fetch_history(client)
    assert len(history.sessions) == HISTORY_PAGE_SIZE + 1
    assert history.sessions_complete is True
    assert len(history.payments) == 1


@pytest.mark.asyncio
async def test_fetch_stops_when_offset_is_ignored():
    """A server that ignores offset returns the same page again: stop, no duplicates."""
    page = [{"session_id": f"s{i}"} for i in range(HISTORY_PAGE_SIZE)]
    client = AsyncMock()

    async def server_action(api_name, endpoint, query_params=None, **kwargs):
        return [] if endpoint == "purchases" else page

    client.async_server_action = AsyncMock(side_effect=server_action)
    history = await async_fetch_history(client)
    assert len(history.sessions) == HISTORY_PAGE_SIZE
    assert client.async_server_action.await_count == 3  # 2 history pages + purchases


def test_write_archive(tmp_path):
    history = PowerPayHistory(sessions=[SESSION], payments=[PURCHASE])
    path = write_history_archive(tmp_path / "exports", history, OSLO)

    assert path.exists()
    assert (path.parent.stat().st_mode & 0o777) == 0o700
    assert not list(path.parent.glob("*.tmp"))
    with zipfile.ZipFile(path) as z:
        assert sorted(z.namelist()) == [
            "export.json",
            "payments.csv",
            "session_lines.csv",
            "sessions.csv",
        ]
        lines = list(csv.DictReader(io.StringIO(z.read("session_lines.csv").decode("utf-8-sig"))))
        # Cell text that would run as a spreadsheet formula is quoted
        assert lines[0]["description"] == "'=SUM(A1)"
        payments = z.read("payments.csv").decode("utf-8-sig")
        assert "Test Båtforening" in payments
        summary = json.loads(z.read("export.json"))
        assert summary["sessions"] == 1
        assert summary["payments"] == 1
        assert summary["session_history_complete"] is True
