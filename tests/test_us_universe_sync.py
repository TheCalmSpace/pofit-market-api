import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.services.us_universe_sync_service import (
    USUniverseSyncService, parse_directory, plan_additions,
)

NOW = datetime(2026, 12, 28, 21, tzinfo=timezone.utc)
NASDAQ = """Symbol|Security Name|Market Category|Test Issue|Financial Status|Round Lot Size|ETF|NextShares
NEW|Example Corp - Common Stock|Q|N|N|100|N|N
ETF|Example Fund|Q|N|N|100|Y|N
NEW.W|Example Corp - Warrants|Q|N|N|100|N|N
TEST|Dummy|Q|Y|N|100|N|N
File Creation Time: 1228202615:30|||||||
"""
NYSE = """ACT Symbol|Security Name|Exchange|CQS Symbol|ETF|Round Lot Size|Test Issue|NASDAQ Symbol
AB.C|Example Company Class C Common Stock|N|ABC|N|100|N|AB.C
OTHR|Other market|A|OTHR|N|100|N|OTHR
PREF|Example Inc - Preferred Stock|N|PREF|N|100|N|PREF
File Creation Time: 1228202615:30|||||||
"""


class USDiscoveryTests(unittest.TestCase):
    def test_official_directory_flags_and_symbol_mapping(self):
        nasdaq, source = parse_directory(NASDAQ, "NASDAQ", NOW, minimum=1)
        nyse, _ = parse_directory(NYSE, "NYSE", NOW, minimum=1)
        self.assertEqual([r["symbol"] for r in nasdaq], ["NEW"])
        self.assertEqual([r["symbol"] for r in nyse], ["AB-C"])
        self.assertEqual(source["directory_rows"], 4)
        self.assertEqual(nyse[0]["exchange"], "NYSE")
        self.assertNotIn("first_listed_date", nyse[0])

    def test_incomplete_stale_and_abnormally_small_files_are_rejected(self):
        for text in (NASDAQ.replace("File Creation Time:", "missing"),
                     NASDAQ.replace("12282026", "12012026"),
                     NASDAQ.replace("TEST|Dummy|Q|Y|N|100|N|N", "TEST|Dummy")):
            with self.assertRaises(ValueError):
                parse_directory(text, "NASDAQ", NOW, minimum=1)
        with self.assertRaises(ValueError):
            parse_directory(NASDAQ, "NASDAQ", NOW)

    def test_existing_and_inactive_and_cross_market_symbols_are_preserved(self):
        rows, _ = parse_directory(NASDAQ, "NASDAQ", NOW, minimum=1)
        for existing in (
            {"symbol": "NEW", "country": "IN", "is_active": True, "exchange": "NSE"},
            {"symbol": "NEW", "country": "US", "is_active": False, "exchange": "NASDAQ"},
            {"symbol": "NEW", "country": "US", "is_active": True, "exchange": "NASDAQ"},
        ):
            additions, skipped = plan_additions(rows, [existing], NOW)
            self.assertFalse(additions)
            self.assertEqual(sum(skipped.values()), 1)
        nyse, _ = parse_directory(NYSE, "NYSE", NOW, minimum=1)
        self.assertFalse(plan_additions(nyse, [{"symbol": "AB.C", "country": "US", "exchange": "NYSE", "is_active": True}], NOW)[0])
        self.assertFalse(plan_additions(rows + rows, [], NOW)[0])

    def test_dry_run_read_only_then_apply_idempotent_insert(self):
        db = MagicMock()
        db.table.return_value.select.return_value.order.return_value.range.return_value.execute.return_value = SimpleNamespace(data=[])
        fetch = lambda url: NASDAQ if "nasdaqlisted" in url else NYSE
        with patch.dict("app.services.us_universe_sync_service.MIN_LISTINGS", {"NASDAQ": 1, "NYSE": 1}):
            service = USUniverseSyncService(db=db, fetch=fetch)
            report = service.run(now=NOW)
            self.assertEqual(report["new_candidates"], 2)
            db.table.return_value.upsert.assert_not_called()
            report = service.run(apply=True, now=NOW)
            self.assertEqual(report["submitted"], 2)
            args, kwargs = db.table.return_value.upsert.call_args
            self.assertEqual(kwargs["on_conflict"], "symbol,exchange")
            self.assertTrue(kwargs["ignore_duplicates"])
            self.assertEqual({r["symbol"] for r in args[0]}, {"NEW", "AB-C"})

    def test_failure_of_second_directory_never_writes(self):
        db = MagicMock()
        fetch = lambda url: NASDAQ if "nasdaqlisted" in url else "invalid"
        with patch.dict("app.services.us_universe_sync_service.MIN_LISTINGS", {"NASDAQ": 1, "NYSE": 1}):
            with self.assertRaises(ValueError):
                USUniverseSyncService(db=db, fetch=fetch).run(apply=True, now=NOW)
        db.table.assert_not_called()


if __name__ == "__main__":
    unittest.main()
