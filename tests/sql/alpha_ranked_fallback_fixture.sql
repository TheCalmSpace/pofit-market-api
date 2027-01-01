-- Isolated PostgreSQL CI fixture, never a production schema migration.
create role anon;
create role authenticated;
create role service_role;
create table public.alpha_portfolio (
 id bigint generated always as identity primary key,
 market text, symbol text, company_name text, exchange text,
 entry_date timestamptz, entry_price double precision, current_price double precision,
 overall_score double precision, growth_score double precision, quality_score double precision,
 financial_strength_score double precision, valuation_score double precision, updated_at timestamptz,
 unique(market,symbol)
);
create table public.alpha_history (
 id bigint generated always as identity primary key, market text, symbol text, company_name text,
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
-- Production Alpha IDs are GENERATED ALWAYS AS IDENTITY. service_role
-- has table privileges but no direct sequence privileges; exercise that exact
-- boundary instead of hiding a permission problem with blanket grants.
revoke all on sequence public.alpha_portfolio_id_seq, public.alpha_history_id_seq from public,service_role;
