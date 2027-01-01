"""Read-only, price-return Alpha reconstruction; never reads or writes legacy NAVs.

Calendar sources (regular equity sessions):
NSE CMTR21775 (2026), CMTR76941 (2026 Muhurat), CMTR78111 (2027).
Nasdaq 2026 holiday schedule, ETA2026-69 and ETA2026-79; 2027 Trading Calendar.
The calendar is explicitly validated through 2027, not guessed beyond it.
"""
from datetime import date, datetime, timedelta, timezone
from math import isfinite
from zoneinfo import ZoneInfo

from app.services.alpha_close_dates import session_cutoff_timestamp

INCEPTION = date(2026, 9, 12)
VALIDATED_THROUGH = date(2027, 12, 31)
US_FORWARD_APPROVED_FROM = datetime(2026, 12, 27, tzinfo=timezone.utc)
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


def _parse_membership(market, events):
    parsed = []
    seen = set()
    for event in events:
        try:
            stamp = datetime.fromisoformat(str(event["performed_at"]).replace("Z", "+00:00"))
            eid, symbol, action = int(event["id"]), event["symbol"].upper(), event["action"]
        except (KeyError, TypeError, ValueError, AttributeError):
            raise ValueError("invalid_membership_event")
        if stamp.tzinfo is None or eid in seen or not symbol.strip() or action not in {"ADD", "REMOVE"}:
            raise ValueError("invalid_membership_event")
        if stamp.astimezone(ZONES[market]).date() < INCEPTION:
            raise ValueError("pre_inception_event")
        seen.add(eid)
        parsed.append((stamp, eid, symbol, action))
    parsed.sort()
    return parsed


def reconstruct(market, end, events, prices, *, final_holdings=None,
                start_session=None):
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
    if start_session is not None:
        if market != "US" or start_session not in sessions:
            raise ValueError("Invalid forward session")
        sessions = [day for day in sessions if day >= start_session]
    benchmark = BENCHMARKS[market]
    blocked = lambda reason, **kw: {"market": market, "status": "blocked", "reason": reason, **kw}
    if len(sessions) < 2:
        return blocked("insufficient_calendar_sessions")
    try:
        parsed = _parse_membership(market, events)
    except ValueError as exc:
        return blocked(str(exc))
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
        if start_session is not None and (len(active) != 15 or "CPRX" in active):
            return blocked("invalid_forward_membership", date=day)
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
            # The index does not depend on any constituent having a valid close.
            "benchmark_nav": 100.0 * positive_close(prices, benchmark, available[-1])
            / positive_close(prices, benchmark, available[0]),
            "original": basket_result("original"), "rebalanced": basket_result("rebalanced")}


def reconstruct_us_forward(end, events, prices, *, final_holdings=None):
    """Fixed, separately labelled period after an actual post-approval CPRX exit.

    Never use price availability to choose or move the baseline. The original
    inception result remains incomplete; only the forward rebalanced basket
    is eligible for publication.
    """
    meta = {"market": "US", "period": "verified-forward"}
    blocked = lambda reason, **kw: {**meta, "status": "blocked", "reason": reason, **kw}
    try:
        parsed = _parse_membership("US", events)
        sessions = expected_sessions("US", end)
    except ValueError as exc:
        return blocked(str(exc))
    removal = next((e for e in parsed if e[0] >= US_FORWARD_APPROVED_FROM
                    and e[2:] == ("CPRX", "REMOVE")), None)
    if removal is None:
        return blocked("awaiting_recorded_cprx_removal")
    stamp, eid, _, _ = removal
    meta.update(removal_event_id=eid, removal_at=stamp.isoformat())
    anchor = next((day for day in sessions if session_close("US", day) >= stamp), None)
    if anchor is None:
        return blocked("awaiting_first_completed_close")
    meta["baseline_date"] = anchor
    if any(e > removal and e[2:] == ("CPRX", "ADD") for e in parsed):
        return blocked("cprx_reintroduced")
    result = reconstruct("US", end, events, prices, final_holdings=final_holdings,
                         start_session=anchor)
    return {**result, **meta}


def reconstruct_us_inception_without_cprx(official, events, prices):
    """Reconstruct the historical rebalanced basket, excluding only CPRX.

    Replay the original ledger without CPRX's ADD/REMOVE events. The existing
    close-based engine retains units between events and rebalances at the
    recorded execution closes; later entrants are never backdated. After the
    recorded vacancy repair, the same holdings and weight changes as verified
    forward Alpha compound on the reconstructed NAV. This remains hypothetical
    inception performance, not a replacement for the actual historical record.
    """
    base = {"market": "US", "period": "reconstructed-inception",
            "hypothetical": True, "excluded_symbols": ["CPRX"],
            "reconstruction_method": "recorded_rebalances_excluding_cprx"}
    blocked = lambda reason, **kw: {**base, "status": "blocked", "reason": reason, **kw}
    if (official.get("market") != "US" or official.get("status") != "audit_only"
            or official.get("daily_complete") is not True
            or official.get("price_basis") != "unadjusted_close_price_return"):
        return blocked("official_audit_incomplete")
    original = set(official.get("initial_holdings", []))
    if "CPRX" not in original or len(original) < 2:
        return blocked("unverified_original_cprx_membership")
    try:
        end = date.fromisoformat(official["end"])
        parsed = _parse_membership("US", events)
    except (KeyError, TypeError, ValueError):
        return blocked("invalid_original_date_range_or_membership")
    # Never silently exclude a future accidental reinsertion after the approved
    # permanent exit. That would contradict the actual forward portfolio.
    removal = next((e for e in parsed if e[0] >= US_FORWARD_APPROVED_FROM
                    and e[2:] == ("CPRX", "REMOVE")), None)
    if removal and any(e > removal and e[2:] == ("CPRX", "ADD") for e in parsed):
        return blocked("cprx_reintroduced")
    filtered = [e for e in events if e["symbol"].upper() != "CPRX"]
    result = reconstruct("US", end, filtered, prices,
                         final_holdings=set(official.get("final_holdings", [])) - {"CPRX"})
    if result.get("status") != "audit_only":
        return blocked(result.get("reason", "reconstructed_membership_invalid"))
    if set(result["initial_holdings"]) != original - {"CPRX"}:
        return blocked("reconstructed_initial_membership_mismatch")
    if (result["start"], result["end"], result["sessions"]) != (
            official.get("start"), official.get("end"), official.get("sessions")):
        return blocked("invalid_original_date_range")
    if result["rebalanced"]["status"] != "calculated":
        prefix = latest_verified_prefix("US", end, filtered, prices, result)
        if prefix is None:
            return blocked("missing_counterfactual_closes",
                           missing_prices=result["rebalanced"]["missing_prices"])
        result = prefix
    latest = result["rebalanced"]["latest"]
    original_latest = result["original"].get("latest")
    return {**base, "status": "calculated", "start": result["start"], "end": result["end"],
            "sessions": result["sessions"], "daily_complete": result["daily_complete"],
            "holdings_count": latest["holdings_count"],
            "initial_holdings_count": len(original),
            "initial_valid_holdings_count": len(original) - 1,
            "portfolio_nav": latest["portfolio_nav"], "benchmark_nav": latest["benchmark_nav"],
            "original_portfolio_nav": (original_latest["portfolio_nav"] if original_latest else None),
            # Preserve the already-audited daily NAV series in memory for
            # aligned rolling windows. No additional provider or DB reads.
            "rebalanced": result["rebalanced"], "original": result["original"],
            "price_basis": result["price_basis"],
            **({"awaiting_through": result["awaiting_through"]} if result.get("awaiting_through") else {})}


def latest_verified_prefix(market, end, events, prices, result, *, forward=False):
    """Recover only a contiguous verified prefix before a missing close.

    A late or temporarily unavailable price cannot erase all prior verified
    performance. Structural/calendar/membership failures remain fail-closed.
    """
    if result.get("status") == "blocked" and result.get("reason") == "missing_benchmark_sessions":
        missing = result.get("missing_benchmark", [])
    elif result.get("status") == "audit_only" and result.get("rebalanced", {}).get("status") == "incomplete":
        missing = [day for days in result["rebalanced"]["missing_prices"].values() for day in days]
    else:
        return None
    if not missing:
        return None
    sessions = expected_sessions(market, end)
    previous = [day for day in sessions if day < min(missing)
                and positive_close(prices, BENCHMARKS[market], day) is not None]
    if len(previous) < 2:
        return None
    last = previous[-1]
    close = session_close(market, last)
    earlier_events = [e for e in events
                      if datetime.fromisoformat(str(e["performed_at"]).replace("Z", "+00:00")) <= close]
    prefix = (reconstruct_us_forward(date.fromisoformat(last), earlier_events, prices)
              if forward else reconstruct(market, date.fromisoformat(last), earlier_events, prices))
    if prefix.get("status") != "audit_only" or prefix.get("rebalanced", {}).get("status") != "calculated":
        return None
    prefix["awaiting_through"] = sessions[-1]
    return prefix


def independent_us_benchmark(sessions, closes):
    """Contiguous verified index history; never depends on portfolio membership."""
    benchmark = BENCHMARKS["US"]
    available = []
    for day in sessions:
        if positive_close({benchmark: closes}, benchmark, day) is None:
            break
        available.append(day)
    if len(available) < 2:
        return None
    report = {
        "market": "US", "status": "audit_only", "benchmark": benchmark,
        "start": available[0], "end": available[-1], "sessions": len(available),
        "daily_complete": True, "omitted_special_sessions": [],
        "price_basis": "unadjusted_close_price_return",
        "benchmark_nav": 100.0 * float(closes[available[-1]]) / float(closes[available[0]]),
        "benchmark_rows": [{"date": day, "benchmark_nav": 100.0 * float(closes[day]) / float(closes[available[0]])}
                           for day in available],
    }
    if available[-1] != sessions[-1]:
        report["awaiting_through"] = sessions[-1]
    return report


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
    # The US index is independently readable even if the membership audit fails.
    benchmark_audit = None
    benchmark_prices = {}
    if market == "US":
        offset = 0
        while True:
            rows = (supabase.table("historical_prices").select("trade_date,close")
                    .eq("symbol", BENCHMARKS["US"]).eq("source", "yahoo_alpha_daily")
                    .gte("trade_date", INCEPTION.isoformat()).lte("trade_date", cutoff.isoformat())
                    .order("trade_date").range(offset, offset + 999).execute().data or [])
            for row in rows:
                day = str(row["trade_date"])
                if day in benchmark_prices:
                    return {"market": market, "status": "blocked", "reason": "duplicate_daily_close"}
                benchmark_prices[day] = row["close"]
            if len(rows) < 1000:
                break
            offset += 1000
        benchmark_audit = independent_us_benchmark(sessions, benchmark_prices)
    def blocked(reason):
        result = {"market": market, "status": "blocked", "reason": reason}
        if market == "US":
            result["benchmark_audit"] = benchmark_audit
        return result

    # Compare current membership with the full official history, but evaluate
    # the portfolio as of the last completed close, not today's pending picks.
    all_events = AlphaHistoryRepository().get_events_before(
        market, now.isoformat(), since=inception_timestamp(market),
    )
    current = AlphaPortfolioRepository().get_all(market)
    if not membership_audit(current, all_events)["consistent"]:
        return blocked("membership_mismatch")
    close = datetime.fromisoformat(as_of)
    events = [e for e in all_events
              if datetime.fromisoformat(str(e["performed_at"]).replace("Z", "+00:00")) <= close]
    holdings = replay_symbols(events)
    symbols = sorted({row["symbol"].upper() for row in events} | {BENCHMARKS[market]})
    prices = {s: {} for s in symbols}
    if market == "US":
        prices[BENCHMARKS["US"]] = benchmark_prices
        symbols = [symbol for symbol in symbols if symbol != BENCHMARKS["US"]]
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
                    return blocked("duplicate_daily_close")
                prices[symbol][day] = row["close"]
            if len(rows) < 1000:
                break
            offset += 1000
    result = reconstruct(market, cutoff, events, prices, final_holdings=holdings)
    if market == "IN":
        prefix = latest_verified_prefix(market, cutoff, events, prices, result)
        if prefix:
            result["latest_verified"] = prefix
    if market == "US":
        result["benchmark_audit"] = benchmark_audit
        result["forward"] = reconstruct_us_forward(cutoff, events, prices, final_holdings=holdings)
        prefix = latest_verified_prefix(market, cutoff, events, prices, result["forward"], forward=True)
        if prefix:
            result["forward"]["latest_verified"] = prefix
        reconstructed = reconstruct_us_inception_without_cprx(result, events, prices)
        if (reconstructed["status"] == "blocked" and result.get("reason") == "missing_benchmark_sessions"
                and benchmark_audit):
            # A late index bar must not erase a previously complete reconstructed
            # prefix. Keep the same inception anchor and clearly date the gap.
            prefix_end = date.fromisoformat(benchmark_audit["end"])
            prefix_close = session_close("US", prefix_end.isoformat())
            prefix_events = [e for e in events
                             if datetime.fromisoformat(str(e["performed_at"]).replace("Z", "+00:00")) <= prefix_close]
            prefix_official = reconstruct("US", prefix_end, prefix_events, prices)
            reconstructed = reconstruct_us_inception_without_cprx(prefix_official, prefix_events, prices)
            if reconstructed["status"] == "calculated":
                reconstructed["awaiting_through"] = sessions[-1]
        result["reconstructed_inception"] = reconstructed
    return result


def summarize_audit(result):
    """Small read-only heartbeat; do not advertise provisional performance."""
    summary = {k: result[k] for k in ("market", "status", "reason", "start", "end",
               "sessions", "daily_complete", "omitted_special_sessions", "missing_benchmark",
               "period", "baseline_date", "removal_event_id")
               if k in result}
    for name in ("original", "rebalanced"):
        if name in result:
            basket = result[name]
            summary[name] = {"status": basket["status"],
                             "missing_closes": sum(map(len, basket["missing_prices"].values()))}
    if "latest_verified" in result:
        summary["latest_verified_through"] = result["latest_verified"]["end"]
    if "forward" in result:
        summary["forward"] = summarize_audit(result["forward"])
    if "reconstructed_inception" in result:
        reconstructed = result["reconstructed_inception"]
        summary["reconstructed_inception"] = {
            k: reconstructed[k] for k in ("status", "reason", "start", "end", "holdings_count",
                                           "hypothetical", "excluded_symbols", "initial_valid_holdings_count",
                                           "reconstruction_method", "awaiting_through") if k in reconstructed
        }
    return summary
