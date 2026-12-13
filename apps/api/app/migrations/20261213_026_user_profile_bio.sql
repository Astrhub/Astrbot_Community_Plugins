ALTER TABLE market_users
    ADD COLUMN IF NOT EXISTS bio text NOT NULL DEFAULT '' CHECK (char_length(bio) <= 500);
