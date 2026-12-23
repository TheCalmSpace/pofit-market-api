"""Transport budget errors shared without importing the provider."""


class EgressLimitError(RuntimeError):
    """A request or response exceeded the configured acquisition allowance."""


class RunEgressLimitError(EgressLimitError):
    """Only the current bounded operation is exhausted, not the daily ledger."""
