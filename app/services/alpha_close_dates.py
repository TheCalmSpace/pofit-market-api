"""Completed-session cutoffs; benchmark bars determine actual trading dates."""
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

# Official reporting boundary, distinct from experimental pre-launch events.
OFFICIAL_ALPHA_INCEPTION = {"IN": date(2026, 9, 12), "US": date(2026, 9, 12)}

MARKET_CLOSE = {
    "IN": ("Asia/Kolkata", time(16, 30)),
    "US": ("America/New_York", time(17, 0)),
}


US_EARLY_CLOSE_DATES = {date(2026, 11, 27), date(2026, 12, 24), date(2027, 11, 26)}


def session_cutoff_timestamp(market: str, day):
    zone, _ = MARKET_CLOSE[market]
    # Actual session close, including published US half-days.
    close = time(15, 30) if market == "IN" else time(13, 0) if day in US_EARLY_CLOSE_DATES else time(16, 0)
    return datetime.combine(day, close, tzinfo=ZoneInfo(zone)).isoformat()


def completed_date_cutoff(market: str, now: datetime):
    """Conservative end-of-day cutoff, allowing an hour for provider updates."""
    if now.tzinfo is None:
        raise ValueError("A timezone-aware clock is required")
    zone, cutoff = MARKET_CLOSE[market]
    local = now.astimezone(ZoneInfo(zone))
    return local.date() if local.time() >= cutoff else local.date() - timedelta(days=1)


def inception_timestamp(market: str) -> str:
    """Beginning of the official inception day in the market's timezone."""
    zone, _ = MARKET_CLOSE[market]
    return datetime.combine(OFFICIAL_ALPHA_INCEPTION[market], time.min, tzinfo=ZoneInfo(zone)).isoformat()
