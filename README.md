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

### What updates what?

| Data | Source / owner | How to check |
|---|---|---|
| Stock catalogue | Universe Sync | `GET /search?q=RELIANCE` |
| Research scores | Score Sync / persistent queue | `GET /score/RELIANCE` — check the actual calculation timestamp |
| Quotes | Price refresh / market cache | `GET /quote/RELIANCE` — check provider market timestamp |
| Alpha holdings | Top Picks / portfolio reconciliation | `GET /alpha/india` and `GET /alpha/us` |
| Alpha performance | Trading-session NAV snapshots | `GET /alpha/performance-report?market=IN&period=since-inception` |

The Alpha holdings API now reads the latest valid stored score for each member.
Its `score_status` is fresh, stale or unverified (fresh means calculated
within seven days). Score updates never change portfolio entry facts. The
score queue enrolls new active symbols and prioritizes due Alpha holdings.
Ranking retains its previous result when no eligible picks are found.

The shared Yahoo transport enforces a separate bounded allowance for each
operation. Nested calls share that allowance; the SQLite daily allowance
continues across operations and processes on the same host.

### Troubleshooting checklist

1. Check the running revision with `git rev-parse HEAD` and
   `git status --short`; compare against the intended release.
2. Check API responses, not just HTTP status: a missing score, stale quote,
   or incomplete NAV is not proof of fresh market data.
3. Check GitHub Actions for the latest Universe Sync and Score Sync outcomes.
   Review completion, failure and budget-pause counts.
4. On the service host use `systemctl status pofit.service --no-pager` and
   `journalctl -u pofit.service -n 200 --no-pager`.
5. Use the price refresh dry-run (above) before requesting an actual refresh.
   Do not restart repeatedly, delete the ledger, or force historical writes.
6. Treat Alpha score freshness and Alpha return accuracy separately.
   A newly calculated research score does not establish a verified daily NAV.

Do not expose environment secrets in logs or support requests. A successful
test run does not demonstrate production freshness; verify the scheduled
jobs and their timestamps after deployment.

### Coordinated automation (opt-in rollout)

The legacy scheduler remains the default until production verification.
With `POFIT_AUTOMATION_OWNER=oracle` in the service environment:

- GitHub Universe Sync remains responsible for the main catalogue and Personal
  synchronization; the Oracle duplicate universe run is not registered.
- The persistent score queue runs on Oracle every four hours (01:15, 05:15,
  09:15, 13:15, 17:15 and 21:15 IST); the old NSE-only full ingestion is disabled.
- Rankings run at their existing times using stored scores and bounded quote
  refreshes. The scheduled historical NAV writer is intentionally paused in
  this mode until the existing NAV series is reconciled and independently validated.
- Alpha close-price acquisition runs at 19:30 IST for India and 07:30 IST for
  the US, using market-local session dates and completed benchmark bars.
  These jobs store daily prices, not performance claims.
- Public quote requests use a price-only refresh instead of downloading
  financial statements. Historical requests validate their time window and
  never write intraday bars into the daily cache.

**Cutover sequence:** verify Universe Sync succeeds on main, verify the
persistent queue is accessible, deploy the tested release to a single Oracle
scheduler process, and enable the service environment setting. Set the
GitHub repository variable `POFIT_AUTOMATION_OWNER=oracle` at the same
cutover so the Score Sync workflow does not compete. Confirm both owners
and the job outcomes before treating the rollout as complete. Restore both
settings to `legacy` if the coordinated scheduler cannot be verified.
Do not enable the new mode before accepting the temporary NAV-publication
pause. This avoids extending an unverified historical baseline.

**One operational overview:** run `python run_health_check.py` on the
backend host. It is read-only and summarizes queue counts, Alpha score
freshness, last stored NAV dates and the host-local budget. It does not
prove price accuracy, full universe refresh, or project-wide billed egress.

**Alpha close acquisition:** `python run_alpha_closes.py --market IN` is
a no-write plan. Add `--refresh` only to acquire completed daily prices.
The same command supports US. It reports incomplete coverage/budget pauses
and does not alter holdings, scores or NAVs.

### Interpreting growth scores

The v1 scoring formula is unchanged. The score endpoint and the enriched
Alpha holdings now include `growth_input_status` and `growth_input_count`
for the three 3-year CAGR inputs. `missing` means none of those inputs is
available; `partial` means only some exist; `unverified` means no metrics
record was available. A genuine numeric zero is counted as an input.
Clients should present missing inputs as unavailable, not as evidence of
zero business growth. No historical score or ranking is recomputed by this
metadata change.

Before a coordinated-mode rebalance, replay the event history and compare it
with the current holdings. An inconsistent history pauses membership changes
without suppressing score refresh or daily price acquisition. The health
report identifies history-only and portfolio-only symbols. Never manufacture
missing historical REMOVE/ADD events or publish a retrospective NAV from an
unverified portfolio ledger.
