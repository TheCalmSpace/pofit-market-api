import logging
import os
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.combining import OrTrigger
from apscheduler.triggers.cron import CronTrigger

from app.services.daily_top_picks_service import DailyTopPicksService
from app.services.automation_mode import coordinated_automation
from app.services.yahoo_run_scope import priority_market_data
from app.services.yahoo_egress import ledger_usage
from app.services.score_refresh_worker import ScoreRefreshWorker
from app.services.alpha_price_service import AlphaPriceService
from app.services.alpha_verified_reconstruction import audit_cached_market, summarize_audit
from app.services.alpha_verified_reporting import record_verified_audit
from app.services.alpha_portfolio_service import AlphaPortfolioService
from app.services.market_data_service import MarketDataService
from app.services.performance_service import PerformanceService
from app.services.stock_data_ingestion_service import StockDataIngestionService
from app.services.universe_sync_service import UniverseSyncService
from app.utils.symbol import MARKET_BENCHMARKS


scheduler = BackgroundScheduler(
	timezone=ZoneInfo("Asia/Kolkata")
)
_scheduler = scheduler
_scheduler_started = False
_score_heartbeat = {}
_alpha_audit_heartbeat = {}
_ranking_retry_heartbeat = {}
logger = logging.getLogger(__name__)

INGESTION_HOUR = int(os.getenv("STOCK_DATA_INGESTION_HOUR", "6"))
INGESTION_MINUTE = int(os.getenv("STOCK_DATA_INGESTION_MINUTE", "0"))
INGESTION_INTERVAL_HOURS = int(os.getenv("STOCK_DATA_INGESTION_INTERVAL_HOURS", "4"))

# The NSE universe sync discovers new listings and must finish before the
# 06:00 IST stock-data ingestion, so the intended order is
#   NSE Universe Sync -> Stock Data Ingestion -> India Top Picks -> Alpha.
# It is deliberately 05:30 rather than 06:00: the ingestion job's first run
# is pinned to 06:00 IST, so a 06:00 sync would run both concurrently instead
# of sequentially and would put the sync's NSE calls in parallel with
# ingestion's Yahoo calls.
UNIVERSE_SYNC_HOUR = int(os.getenv("NSE_UNIVERSE_SYNC_HOUR", "5"))
UNIVERSE_SYNC_MINUTE = int(os.getenv("NSE_UNIVERSE_SYNC_MINUTE", "30"))


def _refresh_benchmark_quote(market: str):
	"""Refresh the cached quote for `market`'s benchmark index.

	Runs once per market, immediately before that market's performance
	snapshot. Placing it here means the benchmark and the alpha holdings are
	both priced from the same trading session, so the resulting alpha is a
	like-for-like comparison rather than two windows a session apart.

	Cost: exactly one quote call per market per day (measured at roughly
	30 KB for ^NSEI and 34 KB for ^IXIC). No new scheduler and no new job is
	registered - this rides the Top Picks jobs that already run. No historical
	download is requested, and the benchmark is never added to the `stocks`
	universe, so the bounded ingestion job cannot pick it up and start
	refreshing it every 4 hours.

	A failure here must not abort the market run: the snapshot still has to be
	taken, and PerformanceService carries the benchmark NAV forward unchanged
	and reports it as missing, which is the pre-existing behaviour.
	"""
	benchmark_symbol = MARKET_BENCHMARKS.get((market or "").upper())

	if not benchmark_symbol:
		return

	try:
		MarketDataService().refresh_benchmark_quote(benchmark_symbol)
		print(f"Benchmark quote refreshed: {benchmark_symbol} ({market})")
	except Exception:
		logger.exception(
			"Benchmark quote refresh failed for %s (%s)",
			benchmark_symbol,
			market,
		)


def generate_india():
	print("=" * 80)
	print("POFIT Scheduler")
	print("Generating India Top Picks...")
	print("=" * 80)
	service = DailyTopPicksService()
	with priority_market_data():
		result = (service.generate_country("IN", refresh_budget=0, quote_refresh_budget=0)
			if coordinated_automation() else service.generate_country("IN"))
	print(f"Generated {len(result)} India Top Picks")

	alpha_service = AlphaPortfolioService()

	try:
		if result and (not coordinated_automation() or len(result) >= 15):
			if coordinated_automation() and not alpha_service.audit_membership("IN")["consistent"]:
				logger.error("Alpha IN membership audit failed; holding changes paused")
				return
			count = (alpha_service.reconcile_verified_market("IN", result)
				if coordinated_automation() else alpha_service.reconcile_market("IN"))
			print(f"Alpha portfolio updated; holdings={count} (IN)")
		else:
			logger.warning("No eligible picks for IN; keeping existing Alpha holdings")
	except Exception:
		logger.exception("Alpha portfolio update failed for IN")

	if coordinated_automation():
		return  # Separate verified close-price job; no legacy NAV writes.

	_refresh_benchmark_quote("IN")

	try:
		perf_service = PerformanceService()
		perf_service.snapshot_market("IN")
		print("Performance snapshot stored (IN)")
	except Exception:
		logger.exception("Performance snapshot failed for IN")


def generate_usa():
	print("=" * 80)
	print("POFIT Scheduler")
	print("Generating USA Top Picks...")
	print("=" * 80)
	service = DailyTopPicksService()
	with priority_market_data():
		result = (service.generate_country("US", refresh_budget=0, quote_refresh_budget=0)
			if coordinated_automation() else service.generate_country("US"))
	print(f"Generated {len(result)} USA Top Picks")

	alpha_service = AlphaPortfolioService()

	try:
		if result and (not coordinated_automation() or len(result) >= 15):
			if coordinated_automation() and not alpha_service.audit_membership("US")["consistent"]:
				logger.error("Alpha US membership audit failed; holding changes paused")
				return
			count = (alpha_service.reconcile_verified_market("US", result)
				if coordinated_automation() else alpha_service.reconcile_market("US"))
			print(f"Alpha portfolio updated; holdings={count} (US)")
		else:
			logger.warning("No eligible picks for US; keeping existing Alpha holdings")
	except Exception:
		logger.exception("Alpha portfolio update failed for US")

	if coordinated_automation():
		return  # Separate verified close-price job; no legacy NAV writes.

	_refresh_benchmark_quote("US")

	try:
		perf_service = PerformanceService()
		perf_service.snapshot_market("US")
		print("Performance snapshot stored (US)")
	except Exception:
		logger.exception("Performance snapshot failed for US")


def prepare_alpha_entry_references(market: str):
	"""Preflight the prior top 15; never generate a ranking or change holdings."""
	if not coordinated_automation():
		return
	try:
		now = datetime.now(timezone.utc)
		rows = DailyTopPicksService().get_country(market, limit=50)
		stamps = {row.get("generated_at") for row in rows}
		stamp = None
		if len(stamps) == 1 and None not in stamps:
			stamp = datetime.fromisoformat(str(next(iter(stamps))).replace("Z", "+00:00"))
		if not (len(rows) == 50 and len({row.get("symbol") for row in rows}) == 50
				and [row.get("rank") for row in rows] == list(range(1, 51))
				and stamp is not None and stamp.tzinfo is not None
				and now - timedelta(days=7) <= stamp <= now):
			logger.warning("Alpha %s premarket reference preparation skipped; no complete recent ranking", market)
			return
		alpha = AlphaPortfolioService()
		if not alpha.audit_membership(market)["consistent"]:
			logger.error("Alpha %s premarket preparation blocked by membership audit", market)
			return
		logger.info("Alpha %s premarket entry references: %s", market,
			alpha.prepare_entry_references(market, rows, now))
	except Exception:
		logger.exception("Alpha %s premarket entry reference preparation failed", market)


def _complete_today_ranking(rows, now):
	"""Accept only one complete, persisted generation for today's IST date."""
	try:
		symbols = [row.get("symbol") for row in rows]
		if (len(rows) != 50 or not all(isinstance(symbol, str) and symbol.strip()
				for symbol in symbols) or len({symbol.upper() for symbol in symbols}) != 50
				or [row.get("rank") for row in rows] != list(range(1, 51))):
			return False
		stamps = {row.get("generated_at") for row in rows}
		if len(stamps) != 1 or None in stamps:
			return False
		stamp = datetime.fromisoformat(str(next(iter(stamps))).replace("Z", "+00:00"))
		return (stamp.tzinfo is not None and stamp <= now
			and stamp.astimezone(now.tzinfo).date() == now.date())
	except (TypeError, ValueError, OverflowError):
		return False


def retry_daily_rankings(market: str):
	"""Retry today's ranking and Alpha before the local market opens.

	A repaired ranking must still go through the final fallback if the final
	retry is already due. Always re-read the persisted generation; a failed
	or incomplete rebuild must not result in a membership mutation.
	"""
	if not coordinated_automation():
		return
	status = "deferred"
	try:
		service = DailyTopPicksService()
		rows = service.get_country(market, limit=50)
		now = datetime.now(ZoneInfo("Asia/Kolkata"))
		if not _complete_today_ranking(rows, now):
			with priority_market_data():
				service.generate_country(market, refresh_budget=0, quote_refresh_budget=0)
			rows = service.get_country(market, limit=50)
			now = datetime.now(ZoneInfo("Asia/Kolkata"))
			if not _complete_today_ranking(rows, now):
				status = "ranking_unavailable"
				logger.warning("Alpha %s retry deferred; no complete ranking for today", market)
				return
		alpha = AlphaPortfolioService()
		if not alpha.audit_membership(market)["consistent"]:
			status = "membership_inconsistent"
			logger.error("Alpha %s retry blocked by membership audit", market)
			return
		current = {row["symbol"] for row in alpha.alpha_repo.get_all(market)}
		if current == {row["symbol"] for row in rows[:15]}:
			status = "already_matched"
			return
		if now.time() >= time(*_RANKING_RETRY_TIMES[market][-1]):
			alpha.reconcile_ranked_fallback(market, rows)
		else:
			alpha.reconcile_verified_market(market, rows)
		new = {row["symbol"] for row in alpha.alpha_repo.get_all(market)}
		status = "updated" if new != current else "unchanged"
		logger.info("Alpha %s retry: %s", market, status)
	except Exception:
		logger.exception("Alpha %s retry failed or deferred", market)
	finally:
		_ranking_retry_heartbeat[market] = {
			"status": status,
			"checked_at": datetime.now(timezone.utc).isoformat(),
		}


def ingest_stock_data():
	print("=" * 80)
	print("POFIT Scheduler")
	print("Running stock_data ingestion...")
	print("=" * 80)
	service = StockDataIngestionService()
	try:
		report = service.run()
		print(f"Ingestion complete: {report.summary()}")
	except Exception as exc:
		logger.exception("Stock data ingestion failed: %s", exc)


def sync_nse_universe():
	print("=" * 80)
	print("POFIT Scheduler")
	print("Running NSE universe sync...")
	print("=" * 80)
	try:
		report = UniverseSyncService().run()
		print(f"Universe sync complete: {report.summary()}")
		if report.final_status == "FAILED":
			logger.error("NSE universe sync finished with status FAILED: %s", report.summary())
	except Exception as exc:
		# A failed sync must never propagate: APScheduler would log it as a
		# job error, and the ingestion and Top Picks jobs scheduled after it
		# must still run on their normal cadence.
		logger.exception("NSE universe sync failed: %s", exc)


def refresh_scores():
	global _score_heartbeat
	run_status = "failed"
	run_usage = None
	try:
		report = ScoreRefreshWorker().run_multiple_batches()
		run_usage = {
			"requests": report.get("requests", 0),
			"response_bytes": report.get("response_bytes", 0),
			"boundary_pauses": report.get("boundary_pauses", 0),
			"quote_attempts": report.get("quote_attempts", 0),
			"quote_updates": report.get("quote_updates", 0),
		}
		if report["budget_exhausted"]:
			run_status = "budget_paused"
		elif report["total_success"]:
			run_status = "progress"
		elif not report["total_processed"]:
			run_status = "idle"
		logger.info("Score refresh: processed=%s success=%s failed=%s budget_paused=%s usage=%s",
			report["total_processed"], report["total_success"],
			report["total_failed"], report["budget_exhausted"], run_usage)
	except Exception:
		logger.exception("Score refresh failed")
	finally:
		_score_heartbeat = {
			"score_run_at": datetime.now(timezone.utc).isoformat(),
			"score_run_status": run_status,
		}
		if run_usage is not None:
			_score_heartbeat["score_run_usage"] = run_usage


def automation_status():
	"""Operational heartbeat with read-only local ledger, no external requests."""
	running = bool(scheduler.running)
	result = {
		"owner": "oracle" if coordinated_automation() else "legacy",
		"scheduler_running": running,
		"score_job_registered": running and scheduler.get_job("score_refresh") is not None,
		"score_run_at": _score_heartbeat.get("score_run_at"),
		"score_run_status": _score_heartbeat.get("score_run_status"),
	}
	if "score_run_usage" in _score_heartbeat:
		result["score_run_usage"] = dict(_score_heartbeat["score_run_usage"])
	if _alpha_audit_heartbeat:
		result["alpha_audits"] = dict(_alpha_audit_heartbeat)
	result["ranking_retries"] = {market: dict(_ranking_retry_heartbeat.get(market, {}))
		for market in ("IN", "US")}
	result["egress"] = ledger_usage()
	return result


def refresh_alpha_prices(market: str):
	_refresh_and_audit_alpha_prices(market)


def _refresh_and_audit_alpha_prices(market: str):
	try:
		with priority_market_data():
			report, recovery = AlphaPriceService().refresh_market_prices(market)
		logger.info("Alpha close prices %s: %s", market, report)
		if recovery is not None:
			logger.info("Alpha historical coverage %s: %s", market, recovery)
	except Exception:
		logger.exception("Alpha close-price refresh failed for %s", market)
	# Audit the persisted closes after acquisition, even if the provider failed.
	_audit_alpha_from_cache(market)


def _audit_alpha_from_cache(market: str):
	# No legacy NAV reads/writes and no market-data requests. Also used at startup.
	try:
		result = audit_cached_market(market)
		record_verified_audit(market, result)
		audit = summarize_audit(result)
	except Exception:
		logger.exception("Alpha cached-price audit failed for %s", market)
		audit = {"market": market, "status": "failed", "reason": "cache_audit_error"}
		record_verified_audit(market, audit)
	audit["checked_at"] = datetime.now(timezone.utc).isoformat()
	_alpha_audit_heartbeat[market] = audit
	logger.info("Alpha cached-price audit %s: %s", market, audit)


# Reuse one retry job per market (and its max_instances guard). Times are
# deliberately before the earliest local opening in either DST regime.
_RANKING_RETRY_TIMES = {"IN": ((8, 45), (9, 5)), "US": ((12, 30), (18, 20))}
_RANKING_INITIAL_TIMES = {"IN": (8, 0), "US": (9, 30)}


def _ranking_retry_schedule(market: str, now: datetime):
	"""Bounded late pre-open retry and restart catch-up, in IST."""
	zone = ZoneInfo("Asia/Kolkata")
	local = now.astimezone(zone)
	triggers = [
		CronTrigger(hour=hour, minute=minute, timezone=zone)
		for hour, minute in _RANKING_RETRY_TIMES[market]
	]
	options = {"trigger": OrTrigger(triggers)}
	# A restart after the morning job should not wait several hours to
	# recover. Leave at least five minutes before the last scheduled retry;
	# otherwise let that cron fire. The reconciliation itself still enforces
	# the actual market calendar and checks the clock again before writing.
	earliest = datetime.combine(local.date(), time(*_RANKING_INITIAL_TIMES[market]), tzinfo=zone)
	latest = datetime.combine(local.date(), time(*_RANKING_RETRY_TIMES[market][-1]), tzinfo=zone)
	# A restart just after the last retry must not miss the entire session.
	# Use the actual exchange timezone (US daylight saving time included).
	exchange_zone = zone if market == "IN" else ZoneInfo("America/New_York")
	exchange_date = now.astimezone(exchange_zone).date()
	opening = datetime.combine(exchange_date, time(9, 15) if market == "IN" else time(9, 30),
		tzinfo=exchange_zone).astimezone(zone)
	catch_up = local + timedelta(minutes=2)
	if (earliest + timedelta(minutes=5) <= local <= latest - timedelta(minutes=5)
			or latest <= local and catch_up < opening):
		options["next_run_time"] = catch_up
	return options


def start_scheduler():
	global _scheduler_started

	if scheduler.running:
		return scheduler

	coordinated = coordinated_automation()
	if coordinated:
		# Rehydrate the verified public report before serving traffic. A restart
		# must not hide valid cached performance until the next provider job.
		for market in ("IN", "US"):
			_audit_alpha_from_cache(market)
		# GitHub retains catalogue ownership. Oracle alone owns the score queue.
		# No old NSE-only, full-research ingestion competes with that queue.
		scheduler.add_job(refresh_scores, trigger="cron", hour="1,5,9,13,17,21",
			minute=15, id="score_refresh", replace_existing=True,
			next_run_time=datetime.now(ZoneInfo("Asia/Kolkata")) + timedelta(minutes=2),
			coalesce=True, max_instances=1, misfire_grace_time=900)
		# Refresh completed sessions, not intraday quotes. The service checks
		# market-local dates and actual benchmark bars.
		for market, hour, minute, startup_delay in (("IN", "19,20", 30, 8), ("US", "7,8", 30, 15)):
			scheduler.add_job(refresh_alpha_prices, trigger="cron", hour=hour,
				minute=minute, args=[market], id=f"alpha_prices_{market.lower()}",
				replace_existing=True, coalesce=True, max_instances=1,
				next_run_time=datetime.now(ZoneInfo("Asia/Kolkata")) + timedelta(minutes=startup_delay),
				misfire_grace_time=1800)
		for market, hour, minute in (("IN", 7, 5), ("US", 9, 5)):
			scheduler.add_job(prepare_alpha_entry_references, trigger="cron", hour=hour, minute=minute,
				args=[market], id=f"alpha_entry_refs_{market.lower()}", replace_existing=True,
				coalesce=True, max_instances=1, misfire_grace_time=180)
		for market in ("IN", "US"):
			scheduler.add_job(retry_daily_rankings,
				**_ranking_retry_schedule(market, datetime.now(ZoneInfo("Asia/Kolkata"))),
				args=[market], id=f"top_picks_retry_{market.lower()}", replace_existing=True,
				coalesce=True, max_instances=1, misfire_grace_time=180)
	else:
		scheduler.add_job(
			sync_nse_universe,
			trigger="cron",
			hour=UNIVERSE_SYNC_HOUR,
			minute=UNIVERSE_SYNC_MINUTE,
			id="nse_universe_sync",
			replace_existing=True,
			coalesce=True,
			max_instances=1,
		)

		scheduler.add_job(
			ingest_stock_data,
			trigger="interval",
			hours=INGESTION_INTERVAL_HOURS,
			id="stock_data_ingestion",
			replace_existing=True,
			coalesce=True,
			max_instances=1,
			next_run_time=datetime.now(ZoneInfo("Asia/Kolkata")).replace(
				hour=INGESTION_HOUR, minute=INGESTION_MINUTE, second=0, microsecond=0
			),
		)

	scheduler.add_job(
		generate_india,
		trigger="cron",
		hour=8,
		minute=0,
		id="india_top_picks",
		replace_existing=True,
		coalesce=True,
		max_instances=1,
	)

	scheduler.add_job(
		generate_usa,
		trigger="cron",
		hour=9,
		minute=30,
		id="usa_top_picks",
		replace_existing=True,
		coalesce=True,
		max_instances=1,
	)

	scheduler.start()
	_scheduler_started = True

	print("=" * 80)
	print("POFIT Scheduler Started")
	if coordinated:
		print("Coordinated mode: GitHub catalogue; Oracle score queue and Alpha closes")
	else:
		print(f"NSE Universe Sync      : {UNIVERSE_SYNC_HOUR:02d}:{UNIVERSE_SYNC_MINUTE:02d} IST")
		print(f"Stock Data Ingestion: every {INGESTION_INTERVAL_HOURS}h starting {INGESTION_HOUR:02d}:{INGESTION_MINUTE:02d} IST")
	print("India Top Picks       : 08:00 IST")
	print("USA Top Picks         : 09:30 IST")
	print("=" * 80)

	return scheduler


def shutdown_scheduler():
	global _scheduler_started
	if scheduler.running:
		scheduler.shutdown(wait=False)
	_scheduler_started = False
