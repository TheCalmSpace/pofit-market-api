# POFIT Market API

Production-ready FastAPI backend for POFIT market data.

## Project structure

```text
pofit-market-api/
app/
    __init__.py
    main.py
    routers/
        __init__.py
        quote.py
        search.py
        historical.py
    services/
        __init__.py
        yahoo_service.py
    models/
        __init__.py
        quote.py
requirements.txt
README.md
```

## Setup

```powershell
cd pofit-market-api
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
uvicorn app.main:app --reload
```

The API will be available at `http://127.0.0.1:8000`.

## Endpoints

```text
GET /                         Health check
GET /quote/{symbol}           Current quote data
GET /search?q={query}         Symbol search
GET /historical/{symbol}      Historical OHLCV data
```

Historical data supports optional query parameters:

```text
GET /historical/AAPL?period=1mo&interval=1d
```

## Example responses

```json
{
  "status": "POFIT Market API is running",
  "version": "1.0.0"
}
```

```json
{
  "symbol": "AAPL",
  "company_name": "Apple Inc.",
  "current_price": 210.0,
  "currency": "USD",
  "exchange": "NMS",
  "market_cap": 3150000000000,
  "previous_close": 209.5
}
```

## Error handling

Invalid symbols return `404`.
Invalid request parameters return `400`.
Yahoo Finance availability issues return `503`.

## Extension notes

Business logic lives in `app/services/yahoo_service.py`, while routers only translate HTTP requests into service calls. Future features such as financials, balance sheet, cash flow, income statement, and GARP scoring can be added by creating new service methods, Pydantic models, and routers without changing the existing route contracts.

## Maintenance and automated refresh

- **Universe Sync** runs at 02:30 UTC. Main catalogue synchronization has its own job;
  the Personal checkout and downstream sync run only after it succeeds. A missing
  or expired Personal token must not prevent Main catalogue updates.
- **Score Sync** runs at 03:00 UTC. The persistent score queue uses due dates,
  cooldowns, renewable-by-due-date completed jobs and leased claims. A budget
  refusal defers the current job and stops the batch. A stored score is not a
  successful newly calculated score.
- **Oracle scheduler** currently handles NSE sync, bounded ingestion, top picks
  and Alpha snapshots. These still overlap with Actions; do not disable either
  schedule until production ownership and ledger limits have been verified.
- **Price-only refresh**: `python run_price_refresh.py --dry-run --limit 25` is
  read-only. Omit `--dry-run` for a bounded refresh; use `--symbol RELIANCE`
  to target one known stock. Quote-only writes must not change research fields
  or manufacture a provider timestamp. A missing market timestamp means
  freshness is unverified, not a live price.
- **Limits**: the Yahoo/NSE SQLite ledger is host-local, not a project-wide
  billable-egress meter. Never erase the ledger to force a refresh. Measure
  Oracle, Supabase and Actions traffic against the 5 GB monthly ceiling before
  increasing scope or frequency.

Maintenance changes should be tested using mock data and reviewed on a branch
before production deployment. The historical Alpha reconciliation window and
scoring methodology are unchanged. Do not run historical writes to recover
from missing prices.
