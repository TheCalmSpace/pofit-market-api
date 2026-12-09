-- Persistent historical price cache
CREATE TABLE IF NOT EXISTS historical_prices (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    symbol text NOT NULL,
    trade_date date NOT NULL,
    open numeric,
    high numeric,
    low numeric,
    close numeric,
    adj_close numeric,
    volume bigint,
    source text NOT NULL DEFAULT 'yahoo',
    retrieved_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(symbol, trade_date)
);

CREATE INDEX IF NOT EXISTS idx_historical_prices_symbol_date
    ON historical_prices (symbol, trade_date);

GRANT SELECT, INSERT, UPDATE ON public.historical_prices TO service_role;

ALTER TABLE public.historical_prices ENABLE ROW LEVEL SECURITY;

CREATE POLICY service_role_all ON public.historical_prices
    FOR ALL
    TO service_role
    USING (true)
    WITH CHECK (true);
