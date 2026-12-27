"""Per-operation limits for the long-lived, shared Yahoo session."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps


@dataclass
class RunUsage:
    requests: int = 0
    bytes: int = 0


_current_run = ContextVar("yahoo_run", default=None)


@contextmanager
def yahoo_run():
    """Nested operations share one allowance; independent operations do not."""
    usage = _current_run.get()
    if usage is not None:
        yield usage
        return
    usage = RunUsage()
    token = _current_run.set(usage)
    try:
        yield usage
    finally:
        _current_run.reset(token)


def bounded_yahoo_run(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        with yahoo_run():
            return fn(*args, **kwargs)
    return wrapped



_priority_market_data = ContextVar("priority_market_data", default=False)


@contextmanager
def priority_market_data():
    """Only scheduled Alpha acquisition may spend its protected headroom."""
    token = _priority_market_data.set(True)
    try:
        yield
    finally:
        _priority_market_data.reset(token)


def has_priority_market_data():
    return _priority_market_data.get()
