-- PROPOSED additive RPC. Do not apply to production until the isolated SQL
-- regression and the deployment/migration handoff have been reviewed.
-- Original exact-top-15 RPC remains available for the ordinary retry.
create or replace function public.reconcile_alpha_portfolio_ranked_fallback(
    p_market text, p_expected_symbols text[], p_ranked_symbols text[],
    p_selected_symbols text[], p_reference_date date, p_reference_cutoff timestamptz,
    p_generated_at timestamptz
) returns integer
language plpgsql security invoker set search_path = '' set lock_timeout = '3s'
as $$
declare
    v_inception timestamptz;
    v_zone text;
    v_current text[];
    v_replayed text[];
    v_ranked text[];
    v_selected text[] := array[]::text[];
    v_reference_prices jsonb := '{}'::jsonb;
    v_ref record;
    v_symbol text;
    v_benchmark text;
    v_open time;
    v_final_retry time;
    v_stamp timestamptz := clock_timestamp();
    v_pick record;
    v_price double precision;
    v_price_time timestamptz;
begin
    if p_market = 'IN' then
        v_inception := '2026-09-12T00:00:00+05:30';
        v_zone := 'Asia/Kolkata';
        v_benchmark := '^NSEI';
        v_open := time '09:15';
        v_final_retry := time '09:05';
    elsif p_market = 'US' then
        v_inception := '2026-09-12T00:00:00-04:00';
        v_zone := 'America/New_York';
        v_benchmark := '^IXIC';
        v_open := time '09:30';
        v_final_retry := time '18:20';
    else
        raise exception 'Unsupported Alpha market';
    end if;
    if cardinality(p_expected_symbols) is distinct from 15
       or cardinality(p_selected_symbols) is distinct from 15
       or cardinality(p_ranked_symbols) is distinct from 50
       or (select count(distinct sym) from unnest(p_expected_symbols) sym) <> 15
       or (select count(distinct sym) from unnest(p_selected_symbols) sym) <> 15
       or (select count(distinct sym) from unnest(p_ranked_symbols) sym) <> 50 then
        raise exception 'Ranked Alpha fallback requires 15 unique holdings and 50 unique ranked symbols';
    end if;

    -- Serializes both membership and event writes, including legacy writers.
    lock table public.alpha_portfolio, public.alpha_history in share row exclusive mode;
    lock table public.daily_top_picks, public.stocks in share mode;
    v_stamp := clock_timestamp();
    -- Validate again after obtaining locks. The service additionally checks
    -- the exchange trading calendar, including holidays/special sessions.
    if (v_stamp at time zone 'Asia/Kolkata')::time < v_final_retry
       or (v_stamp at time zone v_zone)::time >= v_open
       or p_reference_date is null
       or p_reference_date >= (v_stamp at time zone v_zone)::date
       or p_reference_date < (v_stamp at time zone v_zone)::date - 7
       or p_reference_cutoff is null or p_reference_cutoff > v_stamp
       or (p_reference_cutoff at time zone v_zone)::date <> p_reference_date
       or (p_market='IN' and (p_reference_cutoff at time zone v_zone)::time <> time '15:30')
       or (p_market='US' and (p_reference_cutoff at time zone v_zone)::time not in (time '13:00',time '16:00'))
       or p_generated_at is null or p_generated_at > v_stamp
       or (p_generated_at at time zone 'Asia/Kolkata')::date <> (v_stamp at time zone 'Asia/Kolkata')::date
       or not exists (
           select 1 from public.historical_prices h
           where h.symbol=v_benchmark and h.trade_date=p_reference_date
             and h.source='yahoo_alpha_daily' and h.close>0 and h.close<'Infinity'::numeric
       ) then
        raise exception 'Missing verified reference session or outside final Alpha pre-open window';
    end if;
    select array_agg(symbol order by symbol) into v_current
    from public.alpha_portfolio where market = p_market;
    if v_current is distinct from (select array_agg(sym order by sym) from unnest(p_expected_symbols) sym) then
        raise exception 'Alpha membership changed; retry next cycle';
    end if;
    if exists (
        select 1 from (
            select action, lag(action) over (partition by symbol order by performed_at,id) previous_action
            from public.alpha_history where market=p_market and performed_at>=v_inception
        ) e where action not in ('ADD','REMOVE') or action=previous_action
                 or (previous_action is null and action<>'ADD')
    ) or exists (
        select 1 from public.alpha_history where market=p_market and (performed_at is null or performed_at>v_stamp)
    ) then
        raise exception 'Invalid official Alpha event history';
    end if;
    select array_agg(symbol order by symbol) into v_replayed from (
        select distinct on(symbol) symbol,action from public.alpha_history
        where market=p_market and performed_at>=v_inception
        order by symbol, performed_at desc,id desc
    ) latest where action='ADD';
    if v_current is distinct from v_replayed then
        raise exception 'Official Alpha history does not match membership';
    end if;

    select array_agg(symbol order by rank) into v_ranked
    from public.daily_top_picks where country=p_market;
    if v_ranked is distinct from p_ranked_symbols
       or (select array_agg(rank::integer order by rank) from public.daily_top_picks where country=p_market)
           is distinct from array(select generate_series(1,50))
       or exists (
           select 1 from public.daily_top_picks p where p.country=p_market
           and (p.generated_at is distinct from p_generated_at
             or p.overall_score is null or not (p.overall_score between 0 and 100)
             or not exists (select 1 from public.stocks s where s.symbol=p.symbol
                       and s.country=p_market and s.is_active=true))
       ) then
        raise exception 'Alpha Top 50 changed, expired, inactive, or invalid';
    end if;

    -- Read and lock the same cached references used by the Python planner.
    -- Never accept a price supplied by the caller or reuse an older close.
    for v_ref in select symbol, quote_json::jsonb as quote
        from public.stock_data
        where symbol=any(v_current || v_ranked) order by symbol for share
    loop
        begin
            v_price := (v_ref.quote->>'current_price')::double precision;
            -- Require an explicit zone rather than server-local timestamp parsing.
            if coalesce(v_ref.quote->>'market_timestamp','') !~ '(Z|[+-][0-9]{2}:[0-9]{2})$' then
                continue;
            end if;
            v_price_time := (v_ref.quote->>'market_timestamp')::timestamptz;
        exception when data_exception then
            continue;
        end;
        if v_price > 0 and v_price < 'Infinity'::double precision
           and v_price_time >= p_reference_cutoff
           and v_price_time <= v_stamp + interval '5 minutes'
           and (v_price_time at time zone v_zone)::date=p_reference_date then
            v_reference_prices := v_reference_prices || jsonb_build_object(v_ref.symbol,v_price);
        end if;
    end loop;
    -- Unpriceable existing holdings must remain. Fill the remaining places
    -- in rank order, using only price-verified new entrants.
    foreach v_symbol in array v_current loop
        if not (v_reference_prices ? v_symbol) then
            v_selected := array_append(v_selected,v_symbol);
        end if;
    end loop;
    foreach v_symbol in array v_ranked loop
        exit when cardinality(v_selected)=15;
        if not (v_symbol=any(v_selected)) and
           (v_symbol=any(v_current) or v_reference_prices ? v_symbol) then
            v_selected := array_append(v_selected,v_symbol);
        end if;
    end loop;
    if cardinality(v_selected)<>15 or
       (select array_agg(sym order by sym) from unnest(v_selected) sym)
           is distinct from (select array_agg(sym order by sym) from unnest(p_selected_symbols) sym) then
        raise exception 'Ranked Alpha fallback plan changed or insufficient valid candidates';
    end if;

    -- No change if the selected membership is identical.
    if v_current=(select array_agg(sym order by sym) from unnest(v_selected) sym) then
        return 15;
    end if;
    -- The row locks above have finished. Check wall clock once more before
    -- any event write, not the timestamp at the start of preparation.
    v_stamp := clock_timestamp();
    if (v_stamp at time zone v_zone)::time >= v_open
       or (v_stamp at time zone 'Asia/Kolkata')::date <> (p_generated_at at time zone 'Asia/Kolkata')::date then
        raise exception 'Alpha fallback crossed the pre-open window';
    end if;

    for v_pick in select * from public.daily_top_picks
        where country=p_market and symbol=any(v_selected)
        order by rank
    loop
        if not (v_pick.symbol=any(v_current)) then
            v_price := (v_reference_prices->>v_pick.symbol)::double precision;
            insert into public.alpha_portfolio
                (market,symbol,company_name,exchange,entry_date,entry_price,current_price,
                 overall_score,growth_score,quality_score,financial_strength_score,valuation_score)
            values (p_market,v_pick.symbol,v_pick.company_name,v_pick.exchange,v_stamp,v_price,v_price,
                 v_pick.overall_score,v_pick.growth_score,v_pick.quality_score,
                 v_pick.financial_strength_score,v_pick.valuation_score);
            insert into public.alpha_history(market,symbol,company_name,action,reason,price,score,performed_at)
            values(p_market,v_pick.symbol,v_pick.company_name,'ADD',
                'Added from Daily Top Picks ranked fallback; quote reference, performance at next completed close',
                v_price,v_pick.overall_score,v_stamp);
        else
            update public.alpha_portfolio set company_name=v_pick.company_name,exchange=v_pick.exchange,
                overall_score=v_pick.overall_score,growth_score=v_pick.growth_score,
                quality_score=v_pick.quality_score,financial_strength_score=v_pick.financial_strength_score,
                valuation_score=v_pick.valuation_score,updated_at=v_stamp
            where market=p_market and symbol=v_pick.symbol;
        end if;
    end loop;
    insert into public.alpha_history(market,symbol,company_name,action,reason,price,score,performed_at)
        select market,symbol,company_name,'REMOVE','Removed from Daily Top Picks ranked fallback; verified exit reference available',null,overall_score,v_stamp
        from public.alpha_portfolio where market=p_market and not(symbol=any(v_selected));
    delete from public.alpha_portfolio where market=p_market and not(symbol=any(v_selected));
    if (select count(*) from public.alpha_portfolio where market=p_market) <> 15 then
        raise exception 'Alpha postcondition failed';
    end if;
    return 15;
end;
$$;
revoke all on function public.reconcile_alpha_portfolio_ranked_fallback(text,text[],text[],text[],date,timestamptz,timestamptz) from public,anon,authenticated;
grant execute on function public.reconcile_alpha_portfolio_ranked_fallback(text,text[],text[],text[],date,timestamptz,timestamptz) to service_role;
