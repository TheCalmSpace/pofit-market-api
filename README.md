# POFIT Market API

Main India + USA equity research backend. FastAPI on Oracle, Supabase for data,
GitHub Actions for catalogue/CI, and the separate POFIT web frontend. The
running service does not depend on ChatGPT or Lovable credits. FnO and Personal
are separate projects; never deploy their code through this service.

## What runs automatically

Production uses `POFIT_AUTOMATION_OWNER=oracle` (confirm at
`GET /health/automation`). Keep the matching GitHub repository variable set to
`oracle` so the Actions score fallback does not duplicate work.

| Task | Owner | Schedule (IST) |
|---|---|---|
| India/USA catalogue sync | GitHub Universe Sync, main catalogue job | 08:00 |
| Score and quote rotation | Oracle, persistent queue | 01:15, 05:15, 09:15, 13:15, 17:15, 21:15 |
| India Top 50 | Oracle | 08:00 |
| USA Top 50 | Oracle | 09:30 |
| India Alpha entry-reference preparation | Oracle | 07:05 |
| USA Alpha entry-reference preparation | Oracle | 09:05 |
| India ranking/Alpha retry | Oracle | 08:45, 09:05 |
| USA ranking/Alpha retry | Oracle | 12:30, 18:20 |
| India verified daily closes and report audit | Oracle | 19:30, 20:30 |
| USA verified daily closes and report audit | Oracle | 07:30, 08:30 |
| Deployment check | Oracle systemd timer | every 15 minutes |

Times are scheduled attempts, not guaranteed successful writes. Exchange
calendar and pre-open guards decide whether Alpha may change membership;
after-close jobs verify completed market dates. The calendar is validated
through 2027; review it before the next year. No historical event is backdated.
The scheduler also performs bounded startup catch-up and rehydrates the public
report from the verified cache.

## One health check

On Oracle, from the service checkout (not the FnO checkout):

```bash
cd /home/ubuntu/pofit-market-api
git rev-parse --short HEAD
systemctl is-active pofit.service
.venv/bin/python run_health_check.py
```

Public read-only checks:

- `GET /health/automation` — owner, scheduler, last score run, Alpha audits and
  local egress accounting.
- `GET /daily-top-picks/india`, `GET /daily-top-picks/usa` — check generation,
  50 unique ranked symbols, no duplicate ranks.
- `GET /alpha/india`, `GET /alpha/us` — 15 members each, score freshness
  distinct from entry facts.
- `GET /alpha/performance-report?market=IN&period=1m` (also US and other
  periods) — fractional returns, dates, status, benchmark, and coverage.
- `GET /alpha/performance` — percentage summary (not fractional). Do not
  multiply those summary returns by 100 again.
- `GET /score/RELIANCE` / `GET /score/AAPL` — score, input coverage,
  calculation time. `GET /quote/{symbol}` — price and market timestamp.

A HTTP 200 alone does not prove a fresh price or valid return. Check the result,
date, and status. A queue with pending entries is not a failed scheduler.
Completed jobs renew when due. Insufficient fundamentals and provider failures
are deferred instead of deleting the last valid data.

## Alpha rules

- NIFTY 50 (`^NSEI`) for India, NASDAQ Composite (`^IXIC`) for USA.
- NAV starts at 100 on the first completed official close: India 15 September
  2026, USA 14 September 2026. Cumulative price returns compound, with equal
  weights on recorded rebalances and drifting weights between them. No dividends
  or trading costs are modeled; this is research performance, not real trading.
- Rolling periods use the last completed close on or before the exact calendar
  lookback. Do not shorten a period just to display a number. Six months and one
  year remain unavailable until sufficient history exists.
- For the historical USA portfolio, CPRX was an invalid inception constituent.
  Actual inception performance stays unavailable. Reconstructed returns
  excluding CPRX are hypothetical, using recorded rebalances without backdating
  replacements. Actual forward tracking starts at the verified 28 December
  2026 close. Display independent benchmark values even when portfolio values
  are unavailable.
- Missing provider data is not zero return. Carry the last verified result,
  with its date and coverage warning. Never invent a historical close or mutate
  the ledger to remove a historical error.
- Ordinary rebalances use today's complete Top 50 and verified references.
  Membership and recorded events must agree. The ranked-fallback improvement
  (PR #35) adds a final pre-open attempt: a missing candidate may be skipped,
  an unpriceable incumbent retained, and transport/budget failures defer the
  whole change. The new service-role RPC must exist before enabling that code.
- The consolidated `/alpha/performance-periods?market=IN|US` endpoint and
  reconstructed monthly report (PR #36) are pending release at this guide's
  preparation. Clients should prefer actual returns, label reconstructed
  reports, and use N/A for missing data.

## Growth and resource limits

The v1 scoring formula is unchanged. Growth metadata distinguishes available,
partial, missing and unverified inputs for revenue, EPS and free-cash-flow
3-year CAGR. A real numeric zero is not a missing input. Provider gaps must
not be treated as evidence of zero growth. Preserve last-known-good scores.
Do not force a full universe refresh or raise resource limits to clear backlog.
Daily ledger is host-local, with operation and monthly safeguards; it is not
the provider's total billable-egress meter. Never clear the budget ledger.

## Safe maintenance

1. Use a branch and review the exact diff. Run `python -m pytest -q tests`
   against test-only configuration, never production credentials.
2. Require green Maintenance regression tests for the exact PR head and
   the resulting main SHA. Add isolated PostgreSQL regression for SQL changes.
3. Apply database migrations only after specific approval, schema and grants
   checks. Additive RPCs must be installed before callers are deployed.
4. The Oracle deployment timer fast-forwards approved code-only changes after
   green main CI, restarts pofit.service, checks health, and rolls back on
   failure. SQL/workflow/dependency/documentation changes require a controlled
   manual handoff; do not weaken its file allowlist or CI/health gates.
5. Verify both markets, all periods, scores and freshness on the live site.
   Observe actual next pre-open retry outcomes before declaring them healthy.
6. For a failure: inspect `journalctl -u pofit.service -n 100 --no-pager` and
   `journalctl -u pofit-deploy.service -n 20 --no-pager`. Do not repeatedly
   restart, reset the budget or backfill production rows. Stop unsafe changes.

## Keep the repository lean

Runtime lives in `app/`: routers (HTTP), services (policy/automation),
repositories (storage), models (response contracts). Keep migrations, CI and
tests as audit/security artifacts. Use `run_health_check.py` as the standard
read-only diagnostic; other historical scripts are not normal operations.
Deprecated scripts and legacy code are retained until a dependency inventory,
backup, and explicit deletion approval are complete. This documentation branch
does not remove files or change runtime behavior.
