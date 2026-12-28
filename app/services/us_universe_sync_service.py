"""Additive US listing discovery. Exchange directories, not Yahoo fundamentals.

Never infer a delisting, rename an existing ticker, or invent an IPO date.
The NSE catalogue and historical Alpha holdings are intentionally untouched.
"""
import argparse
import csv
import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

DIRECTORIES = {
    "NASDAQ": "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt",
    "NYSE": "https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt",
}
MAX_BYTES = 4 * 1024 * 1024
MIN_LISTINGS = {"NASDAQ": 2000, "NYSE": 1000}
# The existing cache is keyed by symbol, and Yahoo uses a hyphen for classes.
SYMBOL = re.compile(r"^[A-Z][A-Z0-9]{0,9}(?:[.-][A-Z])?$")
NON_EQUITY = re.compile(
    r"\b(?:warrants?|rights?|units?|preferred (?:stock|shares?|securities)|"
    r"depositary shares? representing|notes due|bonds due|debentures|"
    r"nextshares|exchange.traded (?:fund|note))\b", re.I
)


def canonical_symbol(symbol):
    return str(symbol or "").strip().upper().replace(".", "-")


def download(url):
    request = Request(url, headers={"User-Agent": "POFIT catalogue sync/1.0"})
    with urlopen(request, timeout=30) as response:
        data = response.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("US directory exceeded download limit")
    return data.decode("utf-8-sig")


def parse_directory(content, exchange, now, minimum=None):
    """Validate complete, recent directory before returning any candidates."""
    rows = list(csv.reader(content.splitlines(), delimiter="|"))
    if len(rows) < 3:
        raise ValueError(f"{exchange}: empty directory")
    header = rows[0]
    key = "Symbol" if exchange == "NASDAQ" else "ACT Symbol"
    required = {key, "Security Name", "ETF", "Test Issue"}
    if exchange == "NYSE":
        required.add("Exchange")
    if not required.issubset(header) or len(header) != len(set(header)):
        raise ValueError(f"{exchange}: unexpected directory header")
    footer = rows[-1][0] if rows[-1] else ""
    if not footer.startswith("File Creation Time:"):
        raise ValueError(f"{exchange}: missing directory footer")
    try:
        stamp = datetime.strptime(footer.split(":", 1)[1].strip(), "%m%d%Y%H:%M")
        stamp = stamp.replace(tzinfo=ZoneInfo("America/New_York")).astimezone(timezone.utc)
    except ValueError as exc:
        raise ValueError(f"{exchange}: invalid creation timestamp") from exc
    if not now - timedelta(days=7) <= stamp <= now + timedelta(hours=2):
        raise ValueError(f"{exchange}: stale or future-dated directory")
    candidates = []
    raw_count = 0
    seen = set()
    for row in rows[1:-1]:
        if len(row) != len(header):
            raise ValueError(f"{exchange}: truncated directory row")
        item = dict(zip(header, row))
        if exchange == "NYSE" and item["Exchange"] != "N":
            continue
        if item["ETF"] not in {"Y", "N"} or item["Test Issue"] not in {"Y", "N"}:
            raise ValueError(f"{exchange}: invalid instrument flags")
        raw_count += 1
        if item["ETF"] == "Y" or item["Test Issue"] == "Y" or item.get("NextShares") == "Y":
            continue
        ticker = item[key].strip().upper()
        name = item["Security Name"].strip()
        # US directory descriptions include the security class after " - ".
        # Do not classify a company by words occurring in its legal name.
        description = name.split(" - ", 1)[-1] if " - " in name else name
        if not SYMBOL.fullmatch(ticker) or not name or NON_EQUITY.search(description):
            continue
        symbol = canonical_symbol(ticker)
        if symbol in seen:
            raise ValueError(f"{exchange}: duplicate eligible symbol {symbol}")
        seen.add(symbol)
        candidates.append({"symbol": symbol, "company_name": name, "exchange": exchange,
                           "country": "US", "is_active": True, "status": "NEWLY_LISTED"})
    if raw_count < (MIN_LISTINGS[exchange] if minimum is None else minimum):
        raise ValueError(f"{exchange}: implausibly small directory ({raw_count})")
    if len(candidates) < max(1, raw_count // 5):
        raise ValueError(f"{exchange}: implausibly few equity candidates")
    return candidates, {"directory_rows": raw_count, "eligible": len(candidates),
                        "created_at": stamp.isoformat()}


def plan_additions(candidates, existing, now):
    """Respect symbol-level cache uniqueness across both markets and aliases."""
    by_symbol = defaultdict(list)
    for row in existing:
        by_symbol[canonical_symbol(row["symbol"])].append(row)
    counts = Counter(row["symbol"] for row in candidates)
    additions = []
    blocked = Counter()
    for row in candidates:
        symbol = row["symbol"]
        if counts[symbol] != 1:
            blocked["ambiguous_directory_symbol"] += 1
        elif symbol in by_symbol:
            previous = by_symbol[symbol]
            if any(p.get("country") != "US" for p in previous):
                blocked["cross_market_collision"] += 1
            elif not any(p.get("is_active") and p.get("exchange") == row["exchange"] for p in previous):
                blocked["inactive_or_changed_exchange"] += 1
            else:
                blocked["already_listed"] += 1
        else:
            additions.append(dict(row, last_synced_at=now.isoformat()))
    return additions, dict(blocked)


class USUniverseSyncService:
    def __init__(self, db=None, fetch=download):
        self.db = db
        self.fetch = fetch

    def run(self, *, apply=False, now=None):
        now = now or datetime.now(timezone.utc)
        candidates, sources = [], {}
        # Both files must be valid before any database write.
        for exchange, url in DIRECTORIES.items():
            rows, sources[exchange] = parse_directory(self.fetch(url), exchange, now)
            candidates.extend(rows)
        if self.db is None:
            from app.core.supabase import supabase
            self.db = supabase
        existing = []
        for offset in range(0, 1000000, 1000):
            page = (self.db.table("stocks").select("symbol,country,exchange,is_active")
                    .order("id").range(offset, offset + 999).execute().data or [])
            existing.extend(page)
            if len(page) < 1000:
                break
        else:
            raise ValueError("US catalogue scan exceeded page limit")
        additions, blocked = plan_additions(candidates, existing, now)
        # Absence is only an audit signal, never a terminal lifecycle event.
        visible = {row["symbol"] for row in candidates}
        absent = sum(1 for row in existing if row.get("country") == "US" and
                     row.get("is_active") and canonical_symbol(row["symbol"]) not in visible)
        if apply:
            # Idempotent insert; never overwrite financial or stock metadata.
            for start in range(0, len(additions), 200):
                (self.db.table("stocks").upsert(additions[start:start + 200],
                    on_conflict="symbol,exchange", ignore_duplicates=True,
                    returning="minimal").execute())
        return {"market": "US", "dry_run": not apply, "sources": sources,
                "new_candidates": len(additions), "submitted": len(additions) if apply else 0,
                "new_by_exchange": dict(Counter(row["exchange"] for row in additions)),
                "sample_new_symbols": [row["symbol"] for row in additions[:25]],
                "skipped": blocked, "existing_active_not_in_eligible_directory": absent}


def main():
    parser = argparse.ArgumentParser(description="Discover NASDAQ and NYSE listings (dry-run by default)")
    parser.add_argument("--apply", action="store_true", help="Insert only new unambiguous listings")
    args = parser.parse_args()
    print(json.dumps(USUniverseSyncService().run(apply=args.apply), indent=2))


if __name__ == "__main__":
    main()
