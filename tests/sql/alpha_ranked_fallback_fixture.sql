-- Isolated PostgreSQL CI fixture, never a production schema migration.
create role anon;
create role authenticated;
create role service_role;
create table public.alpha_portfolio (
 market text, symbol text, company_name text, exchange text,
 entry_date timestamptz, entry_price double precision, current_price double precision,
 overall_score double precision, growth_score double precision, quality_score double precision,
 financial_strength_score double precision, valuation_score double precision, updated_at timestamptz,
 primary key(market,symbol)
);
create table public.alpha_history (
 id bigint generated always as identity, market text, symbol text, company_name text,
 action text, reason text, price double precision, score double precision, performed_at timestamptz
);
create table public.daily_top_picks (
 country text, symbol text, rank integer, company_name text, exchange text,
 overall_score double precision, growth_score double precision, quality_score double precision,
 financial_strength_score double precision, valuation_score double precision, generated_at timestamptz,
 primary key(country,rank)
);
create table public.stocks (symbol text, country text, is_active boolean);
create table public.stock_data (symbol text primary key, quote_json jsonb);
create table public.historical_prices (symbol text, trade_date date, source text, close numeric);
grant select,insert,update,delete on all tables in schema public to service_role;
grant usage,select on all sequences in schema public to service_role;
