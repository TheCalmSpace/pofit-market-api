"""Compare replayed event membership with actual portfolio membership."""


def replay_symbols(events):
    active = set()
    for event in events:
        symbol = str(event.get("symbol") or "").strip().upper()
        if not symbol:
            continue
        if event.get("action") == "ADD":
            active.add(symbol)
        elif event.get("action") == "REMOVE":
            active.discard(symbol)
    return active


def membership_audit(holdings, events):
    current = {str(row.get("symbol") or "").strip().upper() for row in holdings}
    current.discard("")
    replayed = replay_symbols(events)
    history_only = sorted(replayed - current)
    portfolio_only = sorted(current - replayed)
    return {
        "consistent": not history_only and not portfolio_only and len(current) == len(holdings),
        "portfolio_count": len(current),
        "history_count": len(replayed),
        "history_only": history_only,
        "portfolio_only": portfolio_only,
    }
