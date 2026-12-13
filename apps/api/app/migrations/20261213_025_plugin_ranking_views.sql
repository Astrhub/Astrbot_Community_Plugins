CREATE TABLE IF NOT EXISTS market_plugin_daily_views (
    plugin_id text NOT NULL REFERENCES market_plugins(id) ON DELETE CASCADE,
    view_date date NOT NULL,
    unique_views integer NOT NULL DEFAULT 0 CHECK (unique_views >= 0),
    PRIMARY KEY (plugin_id, view_date)
);

CREATE INDEX IF NOT EXISTS market_plugin_daily_views_date_idx
    ON market_plugin_daily_views (view_date DESC, plugin_id);

CREATE TABLE IF NOT EXISTS market_plugin_view_visitors (
    plugin_id text NOT NULL REFERENCES market_plugins(id) ON DELETE CASCADE,
    view_date date NOT NULL,
    visitor_hash text NOT NULL,
    PRIMARY KEY (plugin_id, view_date, visitor_hash)
);

CREATE INDEX IF NOT EXISTS market_plugin_view_visitors_date_idx
    ON market_plugin_view_visitors (view_date);

CREATE INDEX IF NOT EXISTS market_plugin_likes_recent_idx
    ON market_plugin_likes (created_at DESC, plugin_id);

CREATE INDEX IF NOT EXISTS market_comments_recent_idx
    ON market_comments (created_at DESC, plugin_id)
    WHERE deleted = false;
