from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
import sqlite3

import pytest

from app.services.yahoo_egress import EgressBudget, EgressLimitError, ledger_usage
from app.services.yahoo_run_scope import priority_market_data, has_priority_market_data


def test_regular_calls_preserve_alpha_byte_headroom(tmp_path):
    budget = EgressBudget(tmp_path / "budget.sqlite3", 1000, 100,
                          request_overhead_bytes=10, priority_reserve_bytes=200)
    body, _ = budget.reserve(1000, 100)
    assert body == 790  # body + overhead consumes only the ordinary allowance
    with pytest.raises(EgressLimitError, match="byte budget exhausted"):
        budget.reserve(1, 1)
    with priority_market_data():
        body, _ = budget.reserve(1000, 100)
        assert body == 190
        with pytest.raises(EgressLimitError, match="byte budget exhausted"):
            budget.reserve(1, 1)
    assert not has_priority_market_data()


def test_priority_reserve_requests_and_scope_are_bounded(tmp_path):
    budget = EgressBudget(tmp_path / "budget.sqlite3", 10000, 5,
                          request_overhead_bytes=1, priority_reserve_requests=2)
    for _ in range(3):
        budget.reserve(1, 10)
    with pytest.raises(EgressLimitError, match="request budget exhausted"):
        budget.reserve(1, 1)
    with priority_market_data():
        assert has_priority_market_data()
        # Another worker must not inherit a privileged scheduler context.
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(has_priority_market_data).result() is False
        for _ in range(2):
            budget.reserve(1, 10)
        with pytest.raises(EgressLimitError):
            budget.reserve(1, 1)
    assert not has_priority_market_data()
    with pytest.raises(RuntimeError):
        with priority_market_data():
            raise RuntimeError("provider failure")
    assert not has_priority_market_data()


def test_month_monitor_is_local_read_only_and_keeps_month_records(tmp_path):
    path = tmp_path / "budget.sqlite3"
    assert ledger_usage(path)["status"] == "missing"
    assert not path.exists()
    budget = EgressBudget(path, 1000, 100, request_overhead_bytes=1)
    today = datetime.now(timezone.utc).date()
    old = today.replace(day=1)
    # Preserve previous days from the current month, including beyond 7 days.
    if old != today:
        with sqlite3.connect(path) as conn:
            conn.execute("INSERT INTO egress_daily VALUES (?, ?, ?)", (old.isoformat(), 12, 2))
    budget.reserve(9, 1)
    result = ledger_usage(path)
    assert result["scope"] == "local_provider_ledger"
    assert result["today_accounted_bytes"] == 10
    assert result["month_accounted_bytes"] == (22 if old != today else 10)
    assert result["days_with_records"] == (2 if old != today else 1)
    assert result == ledger_usage(path)
