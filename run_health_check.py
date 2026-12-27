"""Read-only operational overview. Run from the Market API checkout."""
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
load_dotenv()

from app.core.supabase import supabase
from app.repositories.alpha_portfolio_repository import AlphaPortfolioRepository
from app.repositories.alpha_history_repository import AlphaHistoryRepository
from app.services.alpha_membership_audit import membership_audit
from app.services.alpha_close_dates import inception_timestamp
from app.services.alpha_verified_reconstruction import audit_cached_market, summarize_audit
from app.repositories.portfolio_performance_repository import PortfolioPerformanceRepository
from app.repositories.stock_data_repository import StockDataRepository
from app.services.alpha_score_view import with_latest_scores
from app.services.automation_mode import coordinated_automation
from app.services.yahoo_egress import DAILY_BUDGET_DB, PROJECT_DAILY_EGRESS_BYTES, PROJECT_DAILY_REQUESTS


def ledger_status(path=DAILY_BUDGET_DB):
    if not Path(path).exists():
        return {"status": "missing", "scope": "local_host"}
    day = datetime.now(timezone.utc).date().isoformat()
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as conn:
        row = conn.execute("SELECT used_bytes,request_count FROM egress_daily WHERE day=?", (day,)).fetchone()
    used, requests = row or (0, 0)
    return {"status": "available", "scope": "local_host", "utc_day": day,
            "accounted_bytes": used, "requests": requests,
            "daily_byte_limit": PROJECT_DAILY_EGRESS_BYTES,
            "daily_request_limit": PROJECT_DAILY_REQUESTS}


def queue_status():
    counts = {}
    for state in ("pending", "processing", "completed", "failed"):
        response = (supabase.table("score_refresh_queue").select("symbol", count="exact")
                    .eq("status", state).limit(1).execute())
        counts[state] = response.count
    return counts


def alpha_status(market):
    holdings = AlphaPortfolioRepository().get_all(market)
    rows = StockDataRepository().get_alpha_scores([r["symbol"] for r in holdings])
    view = with_latest_scores(holdings, rows)
    latest = PortfolioPerformanceRepository().get_latest(market) or {}
    events = AlphaHistoryRepository().get_events_before(market, datetime.now(timezone.utc).isoformat(), since=inception_timestamp(market))
    audit = audit_cached_market(market)
    verified = market == "IN" and audit.get("status") == "audit_only" and all(
        audit.get(name, {}).get("status") == "calculated" for name in ("original", "rebalanced")
    )
    return {"holdings": len(holdings),
            "score_fresh": sum(r["score_status"] == "fresh" for r in view),
            "score_stale": sum(r["score_status"] == "stale" for r in view),
            "score_unverified": sum(r["score_status"] == "unverified" for r in view),
            "last_stored_nav_date": latest.get("date"),
            "membership_audit": membership_audit(holdings, events),
            "nav_accuracy_verified": verified,
            "verified_close_audit": summarize_audit(audit)}


def report():
    result = {"automation_owner": "oracle" if coordinated_automation() else "legacy",
              "checks": {}}
    for name, check in (("local_egress", ledger_status), ("score_queue", queue_status),
                        ("alpha_india", lambda: alpha_status("IN")),
                        ("alpha_us", lambda: alpha_status("US"))):
        try:
            result["checks"][name] = check()
        except Exception as exc:
            # Never print secrets or full database/provider response bodies.
            result["checks"][name] = {"status": "unavailable", "error_type": type(exc).__name__}
    return result


if __name__ == "__main__":
    print(json.dumps(report(), indent=2, default=str))
