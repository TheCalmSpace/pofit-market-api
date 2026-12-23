"""Explicit, reversible ownership switch for the Oracle scheduler."""
import os


def coordinated_automation() -> bool:
    value = os.getenv("POFIT_AUTOMATION_OWNER", "legacy").strip().lower()
    if value not in {"legacy", "oracle"}:
        raise ValueError("POFIT_AUTOMATION_OWNER must be legacy or oracle")
    return value == "oracle"
