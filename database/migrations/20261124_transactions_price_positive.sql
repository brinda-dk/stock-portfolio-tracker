USE stock_portfolio;

-- Non-destructive migration for existing installations.
-- Existing zero/negative transaction rows must be corrected separately before this runs.
ALTER TABLE transactions DROP CHECK chk_transactions_price;
ALTER TABLE transactions
    ADD CONSTRAINT chk_transactions_price CHECK (price_per_share > 0);
