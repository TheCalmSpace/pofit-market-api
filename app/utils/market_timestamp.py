"""Normalize observed provider time; never synthesize it from fetch time."""
from datetime import datetime, timezone
import math


def parse_market_timestamp(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, (int, float)):
            if not math.isfinite(value) or value <= 0:
                return None
            result = datetime.fromtimestamp(value, tz=timezone.utc)
        elif isinstance(value, (str, datetime)):
            result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if result.tzinfo is None:
                return None
        else:
            return None
        return result.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
