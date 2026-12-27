-- Atomic vacancy-only recovery for confirmed permanently inactive holdings.
-- Entry references are observed prices, not claimed execution prices.
create or replace function public.recover_inactive_alpha_holdings(
    p_market text, p_reference_date date, p_apply boolean default false
) returns jsonb
language plpgsql security invoker set search_path = '' set lock_timeout = '3s'
as $$
declare
    v_stamp timestamptz;
    v_inception timestamptz;
    v_zone text;
    v_benchmark text;
    v_current text[];
    v_replayed text[];
    v_removed text[];
    v_added text[];
    v_rank_count integer;
    v_rank_unique integer;
    v_symbol_unique integer;
    v_generation_count integer;
    v_min_rank integer;
    v_max_rank integer;
    v_generated timestamptz;
    v_candidates jsonb;
    v_pick record;
begin
    if p_market = 'IN' then
        v_inception := '2026-09-12T00:00:00+05:30';
        v_zone := 'Asia/Kolkata';
        v_benchmark := '^NSEI';
    elsif p_market = 'US' then
        v_inception := '2026-09-12T00:00:00-04:00';
        v_zone := 'America/New_York';
        v_benchmark := '^IXIC';
    else
        raise exception 'Unsupported Alpha market';
    end if;

    -- Same lock order as the ordinary atomic rebalance. A concurrent ranking
    -- or catalogue change cannot invalidate the checked membership/ranking.
    lock table public.alpha_portfolio, public.alpha_history in share row exclusive mode;
    lock table public.daily_top_picks, public.stocks in share mode;
    v_stamp := clock_timestamp();
    select array_agg(symbol order by symbol) into v_current
        from public.alpha_portfolio where market=p_market;
    if cardinality(v_current) is distinct from 15 or
       (select count(distinct sym) from unnest(v_current) sym) <> 15 then
        return jsonb_build_object('status','blocked','reason','invalid_current_membership');
    end if;

    -- Missing catalogue rows, suspension and provider/quote errors alone
    -- are NOT confirmed terminal events.
    select array_agg(a.symbol order by a.symbol) into v_removed
        from public.alpha_portfolio a where a.market=p_market
        and exists (select 1 from public.stocks s where s.symbol=a.symbol
                    and s.country=p_market and s.is_active is false
                    and upper(s.status) in ('DELISTED','ACQUIRED','MERGED'))
        and not exists (select 1 from public.stocks s where s.symbol=a.symbol
                        and s.country=p_market and s.is_active is true);
    if coalesce(cardinality(v_removed),0)=0 then
        return jsonb_build_object('status','healthy','holdings',15);
    end if;

    if exists (
        select 1 from (
            select action, lag(action) over(partition by symbol order by performed_at,id) previous_action
            from public.alpha_history where market=p_market and performed_at>=v_inception
        ) e where action not in ('ADD','REMOVE') or action=previous_action
            or (previous_action is null and action<>'ADD')
    ) or exists (
        select 1 from public.alpha_history where market=p_market
        and (performed_at is null or performed_at>v_stamp)
    ) then
        return jsonb_build_object('status','blocked','reason','invalid_official_history','removed_candidates',v_removed);
    end if;
    select array_agg(symbol order by symbol) into v_replayed from (
        select distinct on(symbol) symbol,action from public.alpha_history
        where market=p_market and performed_at>=v_inception
        order by symbol,performed_at desc,id desc
    ) latest where action='ADD';
    if v_current is distinct from v_replayed then
        return jsonb_build_object('status','blocked','reason','membership_history_mismatch','removed_candidates',v_removed);
    end if;

    -- The application derives this date from its validated trading calendar.
    -- Require a real benchmark close for exactly that completed session.
    if p_reference_date is null
       or p_reference_date > (v_stamp at time zone v_zone)::date
       or p_reference_date < (v_stamp at time zone v_zone)::date - 7
       or not exists (select 1 from public.historical_prices h
            where h.symbol=v_benchmark and h.trade_date=p_reference_date
            and h.source='yahoo_alpha_daily' and h.close>0 and h.close<'Infinity'::numeric)
    then
        return jsonb_build_object('status','blocked','reason','missing_verified_reference_session','removed_candidates',v_removed);
    end if;
    select count(*),count(distinct rank),count(distinct symbol),count(distinct generated_at),
        min(rank),max(rank),max(generated_at)
    into v_rank_count,v_rank_unique,v_symbol_unique,v_generation_count,v_min_rank,v_max_rank,v_generated
    from public.daily_top_picks where country=p_market;
    if v_rank_count<15 or v_rank_count>50 or v_rank_unique<>v_rank_count or v_symbol_unique<>v_rank_count
       or v_generation_count<>1 or v_min_rank<>1 or v_max_rank<>v_rank_count
       or v_generated is null or v_generated<v_stamp-interval '1 day' or v_generated>v_stamp
       or exists(select 1 from public.daily_top_picks where country=p_market and generated_at is null)
    then
        return jsonb_build_object('status','blocked','reason','incomplete_or_expired_ranking','removed_candidates',v_removed);
    end if;

    -- Use the highest ranked active, not-already-held candidates that have
    -- a verified daily close or dated quote for precisely the reference date.
    -- The existing holdings and their original entry records are untouched.
    with eligible as (
        select p.*, h.close::double precision as verified_close,
          case when pg_input_is_valid(d.quote_json->>'current_price','double precision')
               then (d.quote_json->>'current_price')::double precision end as quote_price,
          case when pg_input_is_valid(d.quote_json->>'market_timestamp','timestamptz')
               then (d.quote_json->>'market_timestamp')::timestamptz end as quote_time
        from public.daily_top_picks p
        left join public.historical_prices h on h.symbol=p.symbol and h.trade_date=p_reference_date
             and h.source='yahoo_alpha_daily' and h.close>0 and h.close<'Infinity'::numeric
        left join public.stock_data d on d.symbol=p.symbol
        where p.country=p_market and not(p.symbol=any(v_current))
          and p.overall_score between 0 and 100
          and exists(select 1 from public.stocks s where s.symbol=p.symbol
                     and s.country=p_market and s.is_active is true
                     and coalesce(upper(s.status),'') not in ('DELISTED','ACQUIRED','MERGED','SUSPENDED'))
    ), referenced as (
        select *, coalesce(verified_close,case when quote_price>0 and quote_price<'Infinity'::double precision
             and (quote_time at time zone v_zone)::date=p_reference_date
             and quote_time<=v_stamp then quote_price end) as reference_price
        from eligible
    ), picked as (
        select * from referenced where reference_price is not null
        order by rank limit cardinality(v_removed)
    )
    select array_agg(symbol order by rank),jsonb_agg(jsonb_build_object(
        'symbol',symbol,'rank',rank,'reference_price',reference_price
    ) order by rank) into v_added,v_candidates from picked;
    if cardinality(v_added) is distinct from cardinality(v_removed)
       or (select count(distinct sym) from unnest(v_added) sym)<>cardinality(v_removed)
    then
        return jsonb_build_object('status','blocked','reason','insufficient_verified_replacements',
                                  'removed_candidates',v_removed,'reference_date',p_reference_date);
    end if;

    if p_apply is distinct from true then
        return jsonb_build_object('status','preview','removed',v_removed,'added',v_added,
                  'candidates',v_candidates,'reference_date',p_reference_date,'holdings',15);
    end if;

    -- No history updates or deletion. Every vacancy is filled or the
    -- transaction rolls back, and the effective membership timestamp is now.
    insert into public.alpha_history(market,symbol,company_name,action,reason,price,score,performed_at)
        select market,symbol,company_name,'REMOVE',
           'Confirmed terminal catalogue status; no fabricated exit price',
           null,overall_score,v_stamp
        from public.alpha_portfolio where market=p_market and symbol=any(v_removed);
    delete from public.alpha_portfolio where market=p_market and symbol=any(v_removed);
    for v_pick in
        select p.*, (c->>'reference_price')::double precision as reference_price
        from jsonb_array_elements(v_candidates) c
        join public.daily_top_picks p on p.country=p_market and p.symbol=c->>'symbol'
        order by p.rank
    loop
        insert into public.alpha_portfolio(market,symbol,company_name,exchange,entry_date,entry_price,current_price,
                overall_score,growth_score,quality_score,financial_strength_score,valuation_score)
        values(p_market,v_pick.symbol,v_pick.company_name,v_pick.exchange,v_stamp,v_pick.reference_price,v_pick.reference_price,
                v_pick.overall_score,v_pick.growth_score,v_pick.quality_score,v_pick.financial_strength_score,v_pick.valuation_score);
        insert into public.alpha_history(market,symbol,company_name,action,reason,price,score,performed_at)
        values(p_market,v_pick.symbol,v_pick.company_name,'ADD',
          'Highest ranked eligible vacancy replacement; reference session '||p_reference_date::text||
          '; performance starts at next completed close',v_pick.reference_price,v_pick.overall_score,v_stamp);
    end loop;
    if (select count(*) from public.alpha_portfolio where market=p_market)<>15 then
        raise exception 'Alpha vacancy recovery postcondition failed';
    end if;
    return jsonb_build_object('status','replaced','removed',v_removed,'added',v_added,
         'candidates',v_candidates,'holdings',15,'reference_date',p_reference_date,'performed_at',v_stamp);
end;
$$;
revoke all on function public.recover_inactive_alpha_holdings(text,date,boolean) from public,anon,authenticated;
grant execute on function public.recover_inactive_alpha_holdings(text,date,boolean) to service_role;
