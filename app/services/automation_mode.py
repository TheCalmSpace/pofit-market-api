"""One active scheduler by default, with an explicit legacy rollback."""
import logging
import os
from datetime import datetime, timedelta, timezone

import requests

logger = logging.getLogger(__name__)


def coordinated_automation() -> bool:
    value = os.getenv("POFIT_AUTOMATION_OWNER", "oracle").strip().lower()
    if value not in {"legacy", "oracle"}:
        raise ValueError("POFIT_AUTOMATION_OWNER must be legacy or oracle")
    return value == "oracle"


def oracle_score_worker_is_active() -> bool:
    """Only suppress scheduled Actions refresh when Oracle confirms ownership.

    No credentials are sent. Missing, failed, or stale heartbeats keep the
    scheduled Actions run as a bounded fallback. Manual runs remain possible.
    """
    if os.getenv("GITHUB_ACTIONS") != "true" or os.getenv("GITHUB_EVENT_NAME") != "schedule":
        return False
    if not coordinated_automation():
        return False
    try:
        response = requests.get(
            "https://api.pofit.in/health/automation",
            timeout=5,
            headers={"Cache-Control": "no-cache"},
        )
        response.raise_for_status()
        state = response.json()
        if (state.get("owner") != "oracle" or not state.get("scheduler_running")
                or not state.get("score_job_registered")
                or state.get("score_run_status") not in {"progress", "idle", "budget_paused"}):
            return False
        last_run = datetime.fromisoformat(state["score_run_at"].replace("Z", "+00:00"))
        age = datetime.now(timezone.utc) - last_run
        return timedelta(0) <= age <= timedelta(hours=6)
    except (requests.RequestException, KeyError, TypeError, ValueError, AttributeError):
        logger.warning("Oracle score heartbeat not verified; using bounded scheduled fallback")
        return False
