"""Historical price recovery must include exited inception constituents."""
from app.services.alpha_price_service import AlphaPriceService


def test_original_membership_requires_closes_after_exit():
    sessions = ["2026-09-15", "2026-09-16", "2026-09-17", "2026-09-18"]
    events = [
        {"id": 1, "symbol": "ORIGINAL", "action": "ADD",
         "performed_at": "2026-09-14T04:00:00+00:00"},
        {"id": 2, "symbol": "ORIGINAL", "action": "REMOVE",
         "performed_at": "2026-09-16T11:00:00+00:00"},
        {"id": 3, "symbol": "REPLACEMENT", "action": "ADD",
         "performed_at": "2026-09-16T11:00:01+00:00"},
    ]
    rebalanced = AlphaPriceService.required_history_sessions("IN", events, sessions)
    both = AlphaPriceService.required_history_sessions(
        "IN", events, sessions, include_original=True
    )
    assert rebalanced["ORIGINAL"] == set(sessions[:3])
    assert both["ORIGINAL"] == set(sessions)
    assert both["REPLACEMENT"] == set(sessions[2:])
    assert rebalanced["REPLACEMENT"] == both["REPLACEMENT"]


def test_original_starts_at_first_actual_membership_not_empty_session():
    sessions = ["2026-09-15", "2026-09-16", "2026-09-17"]
    events = [{"id": 1, "symbol": "FIRST", "action": "ADD",
               "performed_at": "2026-09-15T11:00:00+00:00"}]
    actual = AlphaPriceService.required_history_sessions(
        "IN", events, sessions, include_original=True
    )
    assert actual == {"FIRST": set(sessions[1:])}


def test_us_membership_uses_eastern_close_with_daylight_saving():
    sessions = ["2026-09-15", "2026-09-16"]
    events = [{"id": 1, "symbol": "US", "action": "ADD",
               "performed_at": "2026-09-15T20:01:00+00:00"}]
    assert AlphaPriceService.required_history_sessions(
        "US", events, sessions, include_original=True
    ) == {"US": {"2026-09-16"}}
