"""Execute the proposed RPC against a disposable PostgreSQL CI database.

The migration is compiled verbatim first, then only its clock is replaced in
the isolated transaction to exercise both markets at deterministic times.
Never execute against an existing or production database.
"""
from pathlib import Path
import os
import subprocess


ROOT = Path(__file__).resolve().parents[2]
SQL = (ROOT / "supabase/migrations/20270101062512_alpha_ranked_fallback_service_only.sql").read_text()
FIXTURE = (Path(__file__).parent / "alpha_ranked_fallback_fixture.sql").read_text()
SIGNATURE = "public.reconcile_alpha_portfolio_ranked_fallback(text,text[],text[],text[],date,timestamptz,timestamptz)"


def exercise(market, benchmark, clock, cutoff):
    # Only this local, disposable CI service may receive the fixture.
    if os.environ.get("POFIT_SQL_TEST") != "disposable-local-postgres":
        raise SystemExit("Refusing to run outside the isolated PostgreSQL CI job")
    sql = f"""
begin;
{FIXTURE}
{SQL}
do $$ begin
 if has_function_privilege('anon','{SIGNATURE}','EXECUTE')
    or has_function_privilege('authenticated','{SIGNATURE}','EXECUTE')
    or not has_function_privilege('service_role','{SIGNATURE}','EXECUTE') then
    raise exception 'Unexpected RPC grants';
 end if;
end $$;
{SQL.replace("clock_timestamp()", f"('{clock}'::timestamptz)")}
insert into public.alpha_portfolio(market,symbol,entry_date,entry_price)
 select '{market}','OLD'||i,'2026-12-01T12:00:00Z',100 from generate_series(0,14) i;
insert into public.alpha_history(market,symbol,action,performed_at)
 select '{market}','OLD'||i,'ADD','2026-12-01T12:00:00Z' from generate_series(0,14) i;
insert into public.stocks select 'OLD'||i,'{market}',true from generate_series(0,14) i;
insert into public.stocks select 'NEW'||i,'{market}',true from generate_series(1,50) i;
insert into public.daily_top_picks(country,symbol,rank,overall_score,generated_at)
 select '{market}','NEW'||i,i,90,'{clock}'::timestamptz from generate_series(1,50) i;
insert into public.stock_data
 select symbol, jsonb_build_object('current_price',100,'market_timestamp','{cutoff}')
 from public.stocks where symbol not in ('OLD14','NEW1','NEW3');
-- Deliberately stale and malformed references must not count as valid.
insert into public.stock_data values
 ('NEW1','{{"current_price":999,"market_timestamp":"2026-12-28T16:00:00+00:00"}}'),
 ('NEW3','{{"current_price":"invalid","market_timestamp":"2026-12-29T16:00:00+00:00"}}');
insert into public.historical_prices values ('{benchmark}','2026-12-29','yahoo_alpha_daily',100);
create function public.fail_history_test() returns trigger language plpgsql as $fn$
begin
 if new.symbol='NEW4' and new.action='ADD' then raise exception 'simulated history failure'; end if;
 return new;
end $fn$;
create trigger fail_history_test before insert on public.alpha_history
 for each row execute function public.fail_history_test();
set local role service_role;
do $test$
declare
 old_symbols text[] := array(select 'OLD'||i from generate_series(0,14) i);
 ranking text[] := array(select 'NEW'||i from generate_series(1,50) i);
 correct text[] := array['OLD14','NEW2'] || array(select 'NEW'||i from generate_series(4,16) i);
 rejected boolean := false;
begin
 -- Wrong selection may not discard the unpriceable incumbent.
 begin
 perform public.reconcile_alpha_portfolio_ranked_fallback(
 '{market}',old_symbols,ranking,ranking[2:16],'2026-12-29','{cutoff}','{clock}');
 exception when others then
 if sqlerrm not like '%plan changed%' then raise; end if;
 rejected := true;
 end;
 if not rejected then raise exception 'Wrong basket was accepted'; end if;

 -- A transaction failing halfway through insertion must roll every write back.
 rejected := false;
 begin
 perform public.reconcile_alpha_portfolio_ranked_fallback(
 '{market}',old_symbols,ranking,correct,'2026-12-29','{cutoff}','{clock}');
 exception when others then
 if sqlerrm not like '%simulated history failure%' then raise; end if;
 rejected := true;
 end;
 if not rejected then raise exception 'Expected write failure not observed'; end if;
 if (select count(*) from public.alpha_history)<>15 or
    (select count(*) from public.alpha_portfolio where symbol like 'OLD%')<>15 then
 raise exception 'Partial mutation escaped rollback';
 end if;
end $test$;
reset role;
drop trigger fail_history_test on public.alpha_history;
set local role service_role;
do $test$
declare
 old_symbols text[] := array(select 'OLD'||i from generate_series(0,14) i);
 ranking text[] := array(select 'NEW'||i from generate_series(1,50) i);
 correct text[] := array['OLD14','NEW2'] || array(select 'NEW'||i from generate_series(4,16) i);
 result integer;
begin
 result := public.reconcile_alpha_portfolio_ranked_fallback(
 '{market}',old_symbols,ranking,correct,'2026-12-29','{cutoff}','{clock}');
 if result<>15 or (select count(*) from public.alpha_portfolio)<>15 or
    (select array_agg(symbol order by symbol) from public.alpha_portfolio)
       is distinct from (select array_agg(s order by s) from unnest(correct) s) or
    (select count(*) from public.alpha_history where action='REMOVE')<>14 or
    (select count(*) from public.alpha_history where action='ADD')<>29 or
    (select count(*) from public.daily_top_picks)<>50 then
 raise exception 'Ranked fallback transaction did not preserve all invariants';
 end if;
end $test$;
reset role;
rollback;
"""
    subprocess.run(
        ["psql", "-X", "-h", "127.0.0.1", "-p", "54329", "-U", "postgres",
         "-d", "pofit_ranked_fallback_test", "-v", "ON_ERROR_STOP=1"],
        input=sql, text=True, check=True, env={**os.environ, "PGPASSWORD": "ci-only"},
    )
    print(f"{market}: isolated ranked fallback SQL passed")


if __name__ == "__main__":
    exercise("IN", "^NSEI", "2026-12-30T03:35:00+00:00", "2026-12-29T15:30:00+05:30")
    exercise("US", "^IXIC", "2026-12-30T12:50:00+00:00", "2026-12-29T16:00:00-05:00")
