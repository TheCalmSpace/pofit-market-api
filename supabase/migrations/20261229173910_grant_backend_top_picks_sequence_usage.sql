-- Allow only the backend to allocate IDs during atomic Top Picks upserts.
GRANT USAGE ON SEQUENCE public.daily_top_picks_id_seq TO service_role;
