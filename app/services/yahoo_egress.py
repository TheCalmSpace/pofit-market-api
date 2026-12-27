import sqlite3
import tempfile
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from curl_cffi.requests import Response, Session
from requests import Session as RequestsSession

from app.services.yahoo_service import YahooService
from app.services.egress_errors import EgressLimitError, RunEgressLimitError
from app.services.yahoo_run_scope import yahoo_run, has_priority_market_data
from app.services.automation_mode import coordinated_automation


DAILY_BUDGET_DB = (
    Path(tempfile.gettempdir()) / "pofit-egress-budget.sqlite3"
)

# Project-wide daily egress ceiling: 100 MB absolute maximum.
# Shared daily operational budget: 80 MB with 20% safety margin below ceiling.
# This is shared across ALL external call paths (Yahoo, NSE, etc.).
# NOTE: The ledger lives in the host's temporary directory. The limit applies
# only to traffic coordinated through that ledger on that host. It does NOT
# guarantee a global 100 MB ceiling across independent hosts or replicas.
PROJECT_ABSOLUTE_EGRESS_CEILING = 100_000_000
PROJECT_DAILY_EGRESS_BYTES = min(PROJECT_ABSOLUTE_EGRESS_CEILING, int(os.getenv("POFIT_DAILY_EGRESS_BYTES", "80000000")))
PROJECT_DAILY_REQUESTS = int(os.getenv("POFIT_DAILY_REQUEST_LIMIT", "3000"))

# Per-run caps for the shared sessions (conservative to leave room for concurrent users).
SHARED_MAX_RESPONSE_BYTES = 5_000_000
SHARED_MAX_REQUESTS = 50

# NSE-specific caps (smaller responses, fewer requests per run).
NSE_MAX_RESPONSE_BYTES = 2_000_000
NSE_MAX_REQUESTS = 10000


class EgressBudget:
    """Shared daily egress budget backed by SQLite.

    All bounded sessions (Yahoo, NSE) should use the same EgressBudget instance
    to enforce a single project-wide daily ceiling.
    """

    def __init__(
        self,
        db_path: Path,
        max_daily_bytes: int,
        max_daily_requests: int,
        request_overhead_bytes: int = 16_384,
        priority_reserve_bytes: int = 0,
        priority_reserve_requests: int = 0,
    ) -> None:
        self.db_path = db_path
        self.max_daily_bytes = max_daily_bytes
        self.max_daily_requests = max_daily_requests
        self.request_overhead_bytes = request_overhead_bytes
        self.priority_reserve_bytes = max(0, min(priority_reserve_bytes, max_daily_bytes))
        self.priority_reserve_requests = max(0, min(priority_reserve_requests, max_daily_requests))
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        with sqlite3.connect(str(self.db_path), timeout=10, isolation_level=None) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS egress_daily ("
                "day TEXT PRIMARY KEY, used_bytes INTEGER NOT NULL, "
                "request_count INTEGER NOT NULL)"
            )

    def reserve(
        self,
        run_remaining: int,
        run_requests_remaining: int,
    ) -> tuple[int, int]:
        """Atomically reserve body capacity and request overhead for today.

        Returns (body_budget, requests_reserved) where requests_reserved is 1.
        Raises EgressLimitError if budget exhausted.
        """
        today = datetime.now(timezone.utc).date().isoformat()
        try:
            with sqlite3.connect(
                str(self.db_path),
                timeout=10,
                isolation_level=None,
            ) as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    "DELETE FROM egress_daily WHERE day < date(?, '-40 days')",
                    (today,),
                )
                row = connection.execute(
                    "SELECT used_bytes, request_count FROM egress_daily WHERE day = ?",
                    (today,),
                ).fetchone()
                used_bytes, request_count = row or (0, 0)
                remaining_bytes = self.max_daily_bytes - used_bytes
                remaining_requests = self.max_daily_requests - request_count
                if not has_priority_market_data():
                    remaining_bytes -= self.priority_reserve_bytes
                    remaining_requests -= self.priority_reserve_requests
                body_budget = min(
                    run_remaining,
                    remaining_bytes - self.request_overhead_bytes,
                )
                req_budget = min(
                    run_requests_remaining,
                    remaining_requests,
                )
                if req_budget <= 0:
                    connection.rollback()
                    raise EgressLimitError(
                        "Daily request budget exhausted or protected Alpha headroom reached; refusing request before network access."
                    )
                if body_budget <= 0:
                    connection.rollback()
                    raise EgressLimitError(
                        "Daily byte budget exhausted or protected Alpha headroom reached; refusing request before network access."
                    )
                connection.execute(
                    "INSERT INTO egress_daily "
                    "(day, used_bytes, request_count) VALUES (?, ?, ?) "
                    "ON CONFLICT(day) DO UPDATE SET "
                    "used_bytes = excluded.used_bytes, "
                    "request_count = excluded.request_count",
                    (
                        today,
                        used_bytes + body_budget + self.request_overhead_bytes,
                        request_count + 1,
                    ),
                )
                connection.commit()
                return body_budget, 1
        except EgressLimitError:
            raise
        except sqlite3.Error as exc:
            raise EgressLimitError(
                "Unable to verify the persistent daily egress budget; refusing network access."
            ) from exc

    def release(self, reserved_body_bytes: int, actual_body_bytes: int) -> None:
        unused = reserved_body_bytes - actual_body_bytes
        if unused <= 0:
            return
        today = datetime.now(timezone.utc).date().isoformat()
        try:
            with sqlite3.connect(
                str(self.db_path),
                timeout=10,
                isolation_level=None,
            ) as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    "UPDATE egress_daily SET used_bytes = used_bytes - ? WHERE day = ? AND used_bytes >= ?",
                    (unused, today, unused),
                )
                connection.commit()
        except sqlite3.Error as exc:
            raise EgressLimitError(
                "Unable to reconcile the persistent daily egress budget; stopping further acquisition."
            ) from exc


_SHARED_BUDGET: Optional["EgressBudget"] = None


def protected_alpha_headroom():
    if coordinated_automation() and os.getenv("GITHUB_ACTIONS") != "true":
        return (max(0, min(15_000_000, PROJECT_DAILY_EGRESS_BYTES // 5)),
                max(0, min(250, PROJECT_DAILY_REQUESTS // 10)))
    return 0, 0


def get_shared_budget() -> "EgressBudget":
    """Return the process-wide shared EgressBudget."""
    global _SHARED_BUDGET
    if _SHARED_BUDGET is None:
        # GitHub's isolated fallback has no Alpha price job. On the Oracle
        # host, reserve headroom inside the same atomic ledger, never above it.
        protected_bytes, protected_requests = protected_alpha_headroom()
        _SHARED_BUDGET = EgressBudget(
            db_path=DAILY_BUDGET_DB,
            max_daily_bytes=PROJECT_DAILY_EGRESS_BYTES,
            max_daily_requests=PROJECT_DAILY_REQUESTS,
            priority_reserve_bytes=protected_bytes,
            priority_reserve_requests=protected_requests,
        )
    return _SHARED_BUDGET


def ledger_usage(path=None):
    """Read-only local acquisition accounting, not cloud-provider billing."""
    path = DAILY_BUDGET_DB if path is None else Path(path)
    today = datetime.now(timezone.utc).date().isoformat()
    month_start = today[:7] + "-01"
    protected_bytes, protected_requests = protected_alpha_headroom()
    base = {"scope": "local_provider_ledger", "utc_day": today,
            "daily_byte_limit": PROJECT_DAILY_EGRESS_BYTES,
            "daily_request_limit": PROJECT_DAILY_REQUESTS,
            "alpha_reserved_bytes": protected_bytes,
            "alpha_reserved_requests": protected_requests}
    if not path.exists():
        return {**base, "status": "missing"}
    try:
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=0.2) as conn:
            daily = conn.execute(
                "SELECT used_bytes, request_count FROM egress_daily WHERE day=?", (today,)
            ).fetchone() or (0, 0)
            month = conn.execute(
                "SELECT COALESCE(SUM(used_bytes),0), COALESCE(SUM(request_count),0), COUNT(*), MIN(day) "
                "FROM egress_daily WHERE day BETWEEN ? AND ?", (month_start, today)
            ).fetchone()
        return {**base, "status": "available", "today_accounted_bytes": daily[0],
                "today_requests": daily[1], "month_accounted_bytes": month[0],
                "month_requests": month[1], "days_with_records": month[2],
                "earliest_month_record": month[3]}
    except sqlite3.Error:
        return {**base, "status": "unavailable"}


class BoundedSessionMixin:
    """Mixin adding per-run and persistent daily egress limits to a session."""

    def __init__(
        self,
        budget: "EgressBudget",
        max_response_bytes: int,
        max_requests: int,
        request_overhead_bytes: int = 16_384,
    ) -> None:
        self._budget = budget
        self.max_response_bytes = max_response_bytes
        self.max_requests = max_requests
        self.request_overhead_bytes = request_overhead_bytes
        self.response_bytes = 0
        self.request_count = 0

    def _check_run_limits(self) -> None:
        if self.request_count >= self.max_requests:
            raise EgressLimitError("HTTP request limit reached for this run.")
        if self.max_response_bytes - self.response_bytes <= 0:
            raise EgressLimitError("Response-byte limit reached for this run.")

    def _reserve_budget(self) -> int:
        run_remaining = self.max_response_bytes - self.response_bytes
        run_req_remaining = self.max_requests - self.request_count
        body_budget, _ = self._budget.reserve(run_remaining, run_req_remaining)
        return body_budget

    def _release_budget(self, reserved: int, actual: int) -> None:
        self._budget.release(reserved, actual)

    @staticmethod
    def _content_length(headers: Dict[str, Any]) -> Optional[int]:
        raw = headers.get("content-length")
        if raw is None:
            return None
        try:
            val = int(raw)
        except (TypeError, ValueError):
            return None
        return val if val >= 0 else None


class BoundedYahooSession(BoundedSessionMixin, Session):
    """curl_cffi Session with shared project-wide egress limits.

    Uses streaming to enforce byte limits during download. This can break
    libraries like yfinance that expect non-streaming responses.
    """

    def __init__(
        self,
        max_response_bytes: int = SHARED_MAX_RESPONSE_BYTES,
        max_requests: int = SHARED_MAX_REQUESTS,
        budget: Optional["EgressBudget"] = None,
    ) -> None:
        Session.__init__(self, impersonate="chrome")
        BoundedSessionMixin.__init__(
            self,
            budget=budget or get_shared_budget(),
            max_response_bytes=max_response_bytes,
            max_requests=max_requests,
        )

    def request(self, method: str, url: str, **kwargs: Any) -> Response:
        self._check_run_limits()
        body_budget = self._reserve_budget()
        self.request_count += 1
        kwargs["stream"] = True
        response = super().request(method, url, **kwargs)

        content_length = self._content_length(response.headers)
        stream_chunk_size = min(64 * 1024, body_budget)
        stream_cushion = (
            min(stream_chunk_size, body_budget // 2)
            if body_budget > stream_chunk_size
            else 0
        )
        body_limit = body_budget - stream_cushion
        if content_length is not None and content_length > body_limit:
            response.close()
            self._release_budget(body_budget, 0)
            raise EgressLimitError(
                "Response declares more bytes than the reserved daily and per-run budget."
            )

        chunks = []
        body_bytes = 0
        try:
            for chunk in response.iter_content(chunk_size=stream_chunk_size):
                if not chunk:
                    continue
                if body_bytes + len(chunk) > body_limit:
                    self.response_bytes += len(chunk)
                    response.close()
                    raise EgressLimitError("Response exceeded its reserved egress budget.")
                body_bytes += len(chunk)
                self.response_bytes += len(chunk)
                chunks.append(chunk)
                if body_bytes == body_limit and content_length is None:
                    response.close()
                    raise EgressLimitError(
                        "Response reached its reserved egress budget without a declared content length."
                    )
        except Exception:
            response.close()
            self._release_budget(body_budget, body_bytes)
            raise

        response.close()
        response._content = b"".join(chunks)
        try:
            response.content = response._content
        except Exception:
            pass
        response._text = ""
        self._release_budget(body_budget, body_bytes)
        return response


class BoundedYahooSessionCompat(BoundedSessionMixin, Session):
    """curl_cffi Session with shared project-wide egress limits (compat mode).

    Does NOT use streaming, so it works with yfinance and other libraries
    that expect standard response objects. Byte limits are enforced after
    the full response is received rather than during streaming.
    """

    def __init__(
        self,
        max_response_bytes: int = SHARED_MAX_RESPONSE_BYTES,
        max_requests: int = SHARED_MAX_REQUESTS,
        budget: Optional["EgressBudget"] = None,
    ) -> None:
        Session.__init__(self, impersonate="chrome")
        BoundedSessionMixin.__init__(
            self,
            budget=budget or get_shared_budget(),
            max_response_bytes=max_response_bytes,
            max_requests=max_requests,
        )

    def request(self, method: str, url: str, **kwargs: Any) -> Response:
        self._check_run_limits()
        body_budget = self._reserve_budget()
        self.request_count += 1
        # Do NOT use streaming - compatibility with yfinance
        kwargs["stream"] = False
        response = super().request(method, url, **kwargs)

        # Enforce byte limit after response is received
        body_bytes = len(response.content) if response.content else 0
        self.response_bytes += body_bytes
        if body_bytes > body_budget:
            self._release_budget(body_budget, body_bytes)
            response.close()
            raise EgressLimitError("Response exceeded its reserved egress budget.")

        self._release_budget(body_budget, body_bytes)
        return response


class SharedYahooSession(BoundedYahooSessionCompat):
    """Shared transport with operation-local counters and the same daily ledger."""

    def request(self, method: str, url: str, **kwargs: Any) -> Response:
        with yahoo_run() as usage:
            if usage.requests >= self.max_requests:
                raise RunEgressLimitError("HTTP request limit reached for this run.")
            if usage.bytes >= self.max_response_bytes:
                raise RunEgressLimitError("Response-byte limit reached for this run.")
            reserved, _ = self._budget.reserve(
                self.max_response_bytes - usage.bytes,
                self.max_requests - usage.requests,
            )
            usage.requests += 1
            kwargs["stream"] = False
            # On uncertain transport failure retain the reservation conservatively.
            response = Session.request(self, method, url, **kwargs)
            actual = len(response.content or b"")
            usage.bytes += actual
            self._release_budget(reserved, actual)
            if actual > reserved:
                response.close()
                raise EgressLimitError("Response exceeded its reserved egress budget.")
            return response


class BoundedNSESession(BoundedSessionMixin, RequestsSession):
    """requests Session with shared project-wide egress limits."""

    def __init__(
        self,
        max_response_bytes: int = NSE_MAX_RESPONSE_BYTES,
        max_requests: int = NSE_MAX_REQUESTS,
        budget: Optional["EgressBudget"] = None,
    ) -> None:
        RequestsSession.__init__(self)
        BoundedSessionMixin.__init__(
            self,
            budget=budget or get_shared_budget(),
            max_response_bytes=max_response_bytes,
            max_requests=max_requests,
        )

    def request(self, method: str, url: str, **kwargs: Any) -> Any:
        self._check_run_limits()
        body_budget = self._reserve_budget()
        self.request_count += 1
        kwargs.setdefault("stream", True)
        response = super().request(method, url, **kwargs)

        content_length = self._content_length(response.headers)
        stream_chunk_size = min(64 * 1024, body_budget)
        stream_cushion = (
            min(stream_chunk_size, body_budget // 2)
            if body_budget > stream_chunk_size
            else 0
        )
        body_limit = body_budget - stream_cushion
        if content_length is not None and content_length > body_limit:
            response.close()
            self._release_budget(body_budget, 0)
            raise EgressLimitError(
                "Response declares more bytes than the reserved daily and per-run budget."
            )

        body_bytes = 0
        chunks = []
        try:
            for chunk in response.iter_content(chunk_size=stream_chunk_size):
                if not chunk:
                    continue
                if body_bytes + len(chunk) > body_limit:
                    self.response_bytes += len(chunk)
                    response.close()
                    raise EgressLimitError("Response exceeded its reserved egress budget.")
                body_bytes += len(chunk)
                self.response_bytes += len(chunk)
                chunks.append(chunk)
                if body_bytes == body_limit and content_length is None:
                    response.close()
                    raise EgressLimitError(
                        "Response reached its reserved egress budget without a declared content length."
                    )
        except Exception:
            response.close()
            self._release_budget(body_budget, body_bytes)
            raise

        response.close()
        response._content = b"".join(chunks)
        try:
            response.content = response._content
        except Exception:
            pass
        self._release_budget(body_budget, body_bytes)
        return response


_shared_yahoo_session: Optional[BoundedYahooSessionCompat] = None


def get_shared_yahoo_session() -> BoundedYahooSessionCompat:
    """Return the process-wide shared BoundedYahooSessionCompat.

    Uses the non-streaming compat session for compatibility with yfinance
    across the current dependency stack while preserving egress limits.
    """
    global _shared_yahoo_session
    if _shared_yahoo_session is None:
        _shared_yahoo_session = SharedYahooSession()
    return _shared_yahoo_session


def create_yahoo_service() -> YahooService:
    """Create a YahooService that uses the shared egress-bounded session."""
    return YahooService(session=get_shared_yahoo_session())


def create_bounded_nse_session() -> BoundedNSESession:
    """Create a BoundedNSESession that uses the shared egress budget."""
    return BoundedNSESession()
