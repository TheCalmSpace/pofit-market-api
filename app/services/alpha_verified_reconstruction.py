"""Read-only, price-return Alpha reconstruction; never reads or writes legacy NAVs.

Calendar sources (regular equity sessions):
NSE CMTR21775 (2026), CMTR76941 (2026 Muhurat), CMTR78111 (2027).
Nasdaq 2026 holiday schedule, ETA2026-69 and ETA2026-79; 2027 Trading Calendar.
The calendar is explicitly validated through 2027, not guessed beyond it.
"""
from datetime import date, datetime, timedelta
from math import isfinite
from zoneinfo import ZoneInfo

from app.services.alpha_close_dates import session_cutoff_timestamp

INCEPTION = date(2026, 9, 12)
VALIDATED_THROUGH = date(2027, 12, 31)
BENCHMARKS = {"IN": "^NSEI", "US": "^IXIC"}
ZONES = {"IN": ZoneInfo("Asia/Kolkata"), "US": ZoneInfo("America/New_York")}
HOLIDAYS = {
    "IN": {
        "2026-09-14", "2026-10-02", "2026-10-20", "2026-11-10",
        "2026-11-24", "2026-12-25", "2027-01-26", "2027-03-10",
        "2027-03-22", "2027-03-26", "2027-04-14", "2027-04-15",
        "2027-04-19", "2027-05-17", "2027-06-16", "2027-10-29",
    },
    "US": {
        "2026-11-26", "2026-12-25", "2027-01-01", "2027-01-18",
        "2027-02-15", "2027-03-26", "2027-05-31", "2027-06-18",
        "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24",
    },
}
SPECIAL = {"IN": {"2026-11-08", "2027-10-29"}, "US": set()}


def session_close(market, day):
    if market == "IN" and day == "2027-10-29":
        raise ValueError("2027 Muhurat close not yet verified")
    return datetime.fromisoformat(session_cutoff_timestamp(market, date.fromisoformat(day)))


def expected_sessions(market, end):
    if market not in BENCHMARKS or not INCEPTION <= end <= VALIDATED_THROUGH:
        raise ValueError("Outside validated Alpha calendar")
    days = []
    day = INCEPTION
    while day <= end:
        label = day.isoformat()
        if label in SPECIAL[market] or (day.weekday() < 5 and label not in HOLIDAYS[market]):
            days.append(label)
        day += timedelta(days=1)
    return days


def positive_close(prices, symbol, day):
    try:
        value = float(prices[symbol][day])
        return value if isfinite(value) and value > 0 else None
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def reconstruct(market, end, events, prices, *, final_holdings=None):
    """Calculate both portfolios using verified unadjusted close prices.

    Start at the first official session close (no hindsight). The original
    basket keeps its initial units; the rebalanced basket resets equal weights
    only when the recorded membership changes, after marking old units to
    the execution close. No missing constituent is excluded or reweighted.

    A documented special-session gap may be bridged for cumulative returns
    only when no membership event occurred in the entire interval between
    the two available closes. No daily NAV is invented for the missing date.
    This is an audit result, not a publication authorization.
    """
    sessions = expected_sessions(market, end)
    benchmark = BENCHMARKS[market]
    blocked = lambda reason, **kw: {"market": market, "status": "blocked", "reason": reason, **kw}
    if len(sessions) < 2:
        return blocked("insufficient_calendar_sessions")
    parsed = []
    seen = set()
    for event in events:
        try:
            stamp = datetime.fromisoformat(str(event["performed_at"]).replace("Z", "+00:00"))
            eid, symbol, action = int(event["id"]), event["symbol"].upper(), event["action"]
        except (KeyError, TypeError, ValueError, AttributeError):
            return blocked("invalid_membership_event")
        if stamp.tzinfo is None or eid in seen or not symbol.strip() or action not in {"ADD", "REMOVE"}:
            return blocked("invalid_membership_event")
        if stamp.astimezone(ZONES[market]).date() < INCEPTION:
            return blocked("pre_inception_event")
        seen.add(eid)
        parsed.append((stamp, eid, symbol, action))
    parsed.sort()
    missing = [d for d in sessions if positive_close(prices, benchmark, d) is None]
    missing_regular = [d for d in missing if d not in SPECIAL[market]]
    if missing_regular:
        return blocked("missing_benchmark_sessions", missing_benchmark=missing_regular)
    available = [d for d in sessions if d not in missing]
    if not available or available[0] != sessions[0] or available[-1] != sessions[-1]:
        return blocked("missing_session_at_boundary", missing_benchmark=missing)
    for day in missing:
        before = max(d for d in available if d < day)
        after = min(d for d in available if d > day)
        if any(session_close(market, before) < t <= session_close(market, after)
               for t, _, _, _ in parsed):
            return blocked("membership_event_across_special_session_gap", missing_benchmark=missing)
    if any(d == "2027-10-29" for d in available) and market == "IN":
        return blocked("unverified_special_session_cutoff")
    active, membership, pointer = set(), {}, 0
    for day in available:
        close = session_close(market, day)
        while pointer < len(parsed) and parsed[pointer][0] <= close:
            _, _, symbol, action = parsed[pointer]
            if action == "ADD":
                if symbol in active:
                    return blocked("duplicate_add", symbol=symbol)
                active.add(symbol)
            else:
                if symbol not in active:
                    return blocked("remove_without_add", symbol=symbol)
                active.remove(symbol)
            pointer += 1
        if not active:
            return blocked("empty_portfolio", date=day)
        membership[day] = frozenset(active)
    if pointer != len(parsed):
        return blocked("event_after_last_session")
    if final_holdings is not None and active != {s.upper() for s in final_holdings}:
        return blocked("membership_mismatch")
    original = membership[available[0]]
    need = {"original": {}, "rebalanced": {}}
    prior = frozenset()
    for day in available:
        for basket, symbols in (("original", original),
                                ("rebalanced", prior | membership[day])):
            for symbol in symbols:
                if positive_close(prices, symbol, day) is None:
                    need[basket].setdefault(symbol, []).append(day)
        prior = membership[day]

    def basket_result(name):
        if need[name]:
            return {"status": "incomplete", "missing_prices": need[name], "rows": []}
        units, rows = {}, []
        previous_members = frozenset()
        start_index = positive_close(prices, benchmark, available[0])
        for day in available:
            members = original if name == "original" else membership[day]
            nav = sum(units[s] * positive_close(prices, s, day) for s in units) if units else 100.0
            if members != previous_members:
                units = {s: nav / len(members) / positive_close(prices, s, day)
                         for s in sorted(members)}
            bench = 100.0 * positive_close(prices, benchmark, day) / start_index
            rows.append({"date": day, "portfolio_nav": nav, "benchmark_nav": bench,
                         "alpha_pp": nav - bench, "holdings_count": len(members)})
            previous_members = members
        return {"status": "calculated", "rows": rows, "missing_prices": {},
                "latest": rows[-1]}

    return {"market": market, "status": "audit_only", "start": available[0],
            "end": available[-1], "benchmark": benchmark, "sessions": len(available),
            "daily_complete": not missing, "omitted_special_sessions": missing,
            "initial_holdings": sorted(original), "final_holdings": sorted(active),
            "price_basis": "unadjusted_close_price_return",
            "original": basket_result("original"), "rebalanced": basket_result("rebalanced")}


def audit_cached_market(market, now=None):
    """Read the existing verified cache only; no provider calls or NAV writes."""
    from datetime import timezone
    from app.core.supabase import supabase
    from app.repositories.alpha_history_repository import AlphaHistoryRepository
    from app.repositories.alpha_portfolio_repository import AlphaPortfolioRepository
    from app.services.alpha_close_dates import completed_date_cutoff, inception_timestamp
    from app.services.alpha_membership_audit import membership_audit, replay_symbols

    market = market.upper()
    now = now or datetime.now(timezone.utc)
    cutoff = completed_date_cutoff(market, now)
    try:
        sessions = expected_sessions(market, cutoff)
        if len(sessions) < 2:
            return {"market": market, "status": "blocked", "reason": "insufficient_sessions"}
        as_of = session_close(market, sessions[-1]).isoformat()
    except ValueError as exc:
        return {"market": market, "status": "blocked", "reason": str(exc)}
    # Compare current membership with the full official history, but evaluate
    # the portfolio as of the last completed close, not today's pending picks.
    all_events = AlphaHistoryRepository().get_events_before(
        market, now.isoformat(), since=inception_timestamp(market),
    )
    current = AlphaPortfolioRepository().get_all(market)
    if not membership_audit(current, all_events)["consistent"]:
        return {"market": market, "status": "blocked", "reason": "membership_mismatch"}
    close = datetime.fromisoformat(as_of)
    events = [e for e in all_events
              if datetime.fromisoformat(str(e["performed_at"]).replace("Z", "+00:00")) <= close]
    holdings = replay_symbols(events)
    symbols = sorted({row["symbol"].upper() for row in events} | {BENCHMARKS[market]})
    prices = {s: {} for s in symbols}
    for start in range(0, len(symbols), 20):
        offset = 0
        while True:
            rows = (supabase.table("historical_prices").select("symbol,trade_date,close")
                    .in_("symbol", symbols[start:start + 20])
                    .eq("source", "yahoo_alpha_daily")
                    .gte("trade_date", INCEPTION.isoformat()).lte("trade_date", cutoff.isoformat())
                    .order("symbol").order("trade_date").range(offset, offset + 999)
                    .execute().data or [])
            for row in rows:
                day, symbol = str(row["trade_date"]), row["symbol"]
                if day in prices[symbol]:
                    return {"market": market, "status": "blocked", "reason": "duplicate_daily_close"}
                prices[symbol][day] = row["close"]
            if len(rows) < 1000:
                break
            offset += 1000
    return reconstruct(market, cutoff, events, prices, final_holdings=holdings)


def summarize_audit(result):
    """Small read-only heartbeat; do not advertise provisional performance."""
    summary = {k: result[k] for k in ("market", "status", "reason", "start", "end",
               "sessions", "daily_complete", "omitted_special_sessions", "missing_benchmark")
               if k in result}
    for name in ("original", "rebalanced"):
        if name in result:
            basket = result[name]
            summary[name] = {"status": basket["status"],
                             "missing_closes": sum(map(len, basket["missing_prices"].values()))}
    return summary
