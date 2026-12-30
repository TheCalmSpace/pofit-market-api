from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.repositories.stock_repository import StockRepository
from app.repositories.stock_data_repository import StockDataRepository
from app.services.valuation_benchmark_service import ValuationBenchmarkService, valuation_peer_snapshot


def test_active_stock_peer_catalogue_reads_all_pages():
    first = [{"symbol": f"A{i:04d}", "sector": "Tech", "industry": "Software"} for i in range(1000)]
    last = [{"symbol": "Z", "sector": "Tech", "industry": "Software"}]
    with patch("app.repositories.stock_repository.supabase") as db:
        query = db.table.return_value.select.return_value.eq.return_value.order.return_value
        query.range.return_value.execute.side_effect = [SimpleNamespace(data=first), SimpleNamespace(data=last)]
        rows = StockRepository().list_all_active()
        assert [c.args for c in query.range.call_args_list] == [(0, 999), (1000, 1999)]
    assert len(rows) == 1001 and rows[-1]["symbol"] == "Z"


def test_pe_cache_only_reads_scalar_and_all_pages():
    first = [{"symbol": f"A{i:04d}", "pe": 20} for i in range(1000)]
    with patch("app.repositories.stock_data_repository.supabase") as db:
        table = db.table.return_value
        query = table.select.return_value.order.return_value
        query.range.return_value.execute.side_effect = [
            SimpleNamespace(data=first),
            SimpleNamespace(data=[{"symbol": "Z", "pe": 25}]),
        ]
        rows = StockDataRepository().list_all_valuation_pe()
        assert [c.args for c in table.select.call_args_list] == [("symbol,pe:metrics_json->valuation->pe",)] * 2
        assert [c.args for c in query.range.call_args_list] == [(0, 999), (1000, 1999)]
    assert len(rows) == 1001 and rows[-1]["pe"] == 25


def test_peer_benchmark_uses_all_catalogue_rows_and_shares_run_snapshot():
    stocks, data = MagicMock(), MagicMock()
    stocks.list_all_active.return_value = [
        {"symbol": f"A{i}", "sector": "Tech", "industry": "Software"} for i in range(8)
    ]
    data.list_all_valuation_pe.return_value = [
        {"symbol": f"A{i}", "pe": [10, 20, 30, 40, 50, 60, 70, 80][i]} for i in range(8)
    ]
    svc = ValuationBenchmarkService(stocks, data)
    with valuation_peer_snapshot():
        assert svc.build_relative_pe("A7", 80) == 2.0
        assert svc.build_relative_pe("A0", 10) == 0.2
    stocks.list_all_active.assert_called_once()
    data.list_all_valuation_pe.assert_called_once()
    data.list_all_metrics.assert_not_called()
    assert not svc._is_valid_pe(True)
