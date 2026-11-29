-- AstrBot 4.30 官方插件市场分类 ID：旧值直接改写为新值。
-- 旧的 CHECK 约束不允许新 ID，必须先删除再改写数据，最后用新集合重建。

ALTER TABLE market_plugins
    DROP CONSTRAINT IF EXISTS market_plugins_category_check;

UPDATE market_plugins SET category = 'ai_context' WHERE category = 'ai_tools';
UPDATE market_plugins SET category = 'integration' WHERE category = 'integrations';
UPDATE market_plugins SET category = 'utility' WHERE category = 'utilities';

UPDATE market_plugins
   SET suggested_category = 'ai_context'
 WHERE suggested_category = 'ai_tools';
UPDATE market_plugins
   SET suggested_category = 'integration'
 WHERE suggested_category = 'integrations';
UPDATE market_plugins
   SET suggested_category = 'utility'
 WHERE suggested_category = 'utilities';

UPDATE plugin_artifacts
   SET suggested_category = 'ai_context'
 WHERE suggested_category = 'ai_tools';
UPDATE plugin_artifacts
   SET suggested_category = 'integration'
 WHERE suggested_category = 'integrations';
UPDATE plugin_artifacts
   SET suggested_category = 'utility'
 WHERE suggested_category = 'utilities';

ALTER TABLE market_plugins
    ADD CONSTRAINT market_plugins_category_check
    CHECK (category IN (
        'utility', 'ai_context', 'entertainment', 'game', 'media',
        'productivity', 'integration', 'platform_adapter',
        'provider_adapter', 'other'
    ));
