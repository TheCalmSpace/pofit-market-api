-- Only the backend service role may request a complete, audited rebalance.
create or replace function public.reconcile_alpha_portfolio_verified(
    p_market text, p_expected_symbols text[], p_pick_symbols text[], p_min_quote_date date
) returns integer
language plpgsql security invoker set search_path = ''
as $$
declare
    v_inception timestamptz;
    v_zone text;
    v_current text[];
    v_replayed text[];
    v_picks text[];
    v_stamp timestamptz := clock_timestamp();
    v_pick record;
    v_quote jsonb;
    v_price double precision;
    v_price_time timestamptz;
begin
    if p_market = 'IN' then
        v_inception := '2026-09-12T00:00:00+05:30';
        v_zone := 'Asia/Kolkata';
    elsif p_market = 'US' then
        v_inception := '2026-09-12T00:00:00-04:00';
        v_zone := 'America/New_York';
    else
        raise exception 'Unsupported Alpha market';
    end if;
    if p_min_quote_date is null or p_min_quote_date > (v_stamp at time zone v_zone)::date
       or p_min_quote_date < (v_stamp at time zone v_zone)::date - 7 then
        raise exception 'Invalid Alpha quote cutoff';
    end if;
    if cardinality(p_expected_symbols) is distinct from 15 or cardinality(p_pick_symbols) is distinct from 15
       or (select count(distinct sym) from unnest(p_expected_symbols) sym) <> 15
       or (select count(distinct sym) from unnest(p_pick_symbols) sym) <> 15 then
        raise exception 'Exactly 15 unique current and proposed Alpha holdings required';
    end if;

    -- Serializes both membership and event writes, including legacy writers.
    lock table public.alpha_portfolio, public.alpha_history in share row exclusive mode;
    lock table public.daily_top_picks in share mode;
    v_stamp := clock_timestamp();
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

    select array_agg(symbol order by rank) into v_picks
    from public.daily_top_picks where country=p_market and rank between 1 and 15;
    if v_picks is distinct from p_pick_symbols or exists (
        select 1 from public.daily_top_picks p where p.country=p_market and rank between 1 and 15
        and (p.generated_at is null or p.generated_at < v_stamp - interval '1 day'
             or p.generated_at > v_stamp
             or p.overall_score is null or not (p.overall_score between 0 and 100)
             or not exists (select 1 from public.stocks s where s.symbol=p.symbol
                       and s.country=p_market and s.is_active=true))
    ) then
        raise exception 'Alpha picks changed, expired, inactive, or invalid';
    end if;
    if (select count(distinct rank) from public.daily_top_picks where country=p_market and rank between 1 and 15) <> 15
       or (select count(distinct generated_at) from public.daily_top_picks where country=p_market and rank between 1 and 15) <> 1 then
        raise exception 'Alpha picks not from one complete ranking';
    end if;

    -- Prevalidate all new holdings. Any exception aborts the entire RPC.
    -- Entry quote is a contemporaneous reference, not an executed trade;
    -- performance uses actual subsequent completed closing prices.
    for v_pick in select * from public.daily_top_picks where country=p_market and rank between 1 and 15 loop
        if not (v_pick.symbol=any(v_current)) then
            select quote_json::jsonb into v_quote from public.stock_data where symbol=v_pick.symbol;
            v_price := (v_quote->>'current_price')::double precision;
            v_price_time := (v_quote->>'market_timestamp')::timestamptz;
            if v_price is null or not (v_price > 0 and v_price < 'Infinity'::double precision)
               or v_price_time is null or (v_price_time at time zone v_zone)::date < p_min_quote_date
               or v_price_time > v_stamp + interval '5 minutes' then
                raise exception 'Missing recent valid entry reference for %', v_pick.symbol;
            end if;
            insert into public.alpha_portfolio
                (market,symbol,company_name,exchange,entry_date,entry_price,current_price,
                 overall_score,growth_score,quality_score,financial_strength_score,valuation_score)
            values (p_market,v_pick.symbol,v_pick.company_name,v_pick.exchange,v_stamp,v_price,v_price,
                 v_pick.overall_score,v_pick.growth_score,v_pick.quality_score,
                 v_pick.financial_strength_score,v_pick.valuation_score);
            insert into public.alpha_history(market,symbol,company_name,action,reason,price,score,performed_at)
            values(p_market,v_pick.symbol,v_pick.company_name,'ADD',
                'Added from Daily Top Picks; quote reference, performance at next completed close',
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
        select market,symbol,company_name,'REMOVE','Removed from Daily Top Picks',null,overall_score,v_stamp
        from public.alpha_portfolio where market=p_market and not(symbol=any(p_pick_symbols));
    delete from public.alpha_portfolio where market=p_market and not(symbol=any(p_pick_symbols));
    if (select count(*) from public.alpha_portfolio where market=p_market) <> 15 then
        raise exception 'Alpha postcondition failed';
    end if;
    return 15;
end;
$$;
revoke all on function public.reconcile_alpha_portfolio_verified(text,text[],text[],date) from public,anon,authenticated;
grant execute on function public.reconcile_alpha_portfolio_verified(text,text[],text[],date) to service_role;
