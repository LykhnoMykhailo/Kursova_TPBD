-- Індекси (за темою ПР7). PostgreSQL сам індексує лише PRIMARY KEY і UNIQUE;
-- зовнішні ключі та поля пошуку індексуємо під реальні запити застосунку.
CREATE EXTENSION IF NOT EXISTS pg_trgm;              -- триграми для ILIKE '%…%'
CREATE EXTENSION IF NOT EXISTS pg_stat_statements;   -- статистика запитів (ЛБ4)

-- B-tree по зовнішньому ключу: recipes_using() піднімається деревом рецептів від складника
CREATE INDEX idx_recipe_component_resource ON recipe_component (resource_id);
-- B-tree: stock_total групує залишки за ресурсом (PK stock починається зі складу)
CREATE INDEX idx_stock_resource            ON stock (resource_id);
-- Складений B-tree: список ресурсів модуля з фільтром за категорією
CREATE INDEX idx_resource_domain_category  ON resource (domain_id, category_id);
-- Складений B-tree з порядком: журнал складу, найновіші записи першими
CREATE INDEX idx_movement_warehouse_recent ON stock_movement (warehouse_id, id DESC);
-- Частковий: лише надходження з постачальником (більшість рухів без нього)
CREATE INDEX idx_movement_supplier         ON stock_movement (supplier_id) WHERE supplier_id IS NOT NULL;
-- Hash: точна рівність коментаря «Замовлення #N» (списання по оформленому замовленню)
CREATE INDEX idx_movement_comment_hash     ON stock_movement USING hash (comment);
-- Частковий складений: відкриті кошики користувача (оформлених з часом значно більше)
CREATE INDEX idx_plan_open_carts           ON production_plan (domain_id, user_id) WHERE status = 'draft';
CREATE INDEX idx_plan_item_resource        ON plan_item (resource_id);
CREATE INDEX idx_resource_supplier_sup     ON resource_supplier (supplier_id);
-- GIN (триграми): пошук ресурсу за частиною назви
CREATE INDEX idx_resource_name_trgm        ON resource USING gin (name gin_trgm_ops);
-- GIN (jsonb_path_ops): пошук за характеристиками модуля, напр. attrs @> '{"grade":"M200"}'
CREATE INDEX idx_resource_attrs            ON resource USING gin (attrs jsonb_path_ops);
-- Функціональний: вхід без урахування регістру логіна
CREATE INDEX idx_app_user_lower_name       ON app_user (lower(username));
-- Журнал аудиту: пошук історії запису і BRIN за часом (таблиця росте впорядковано)
CREATE INDEX idx_audit_row                 ON audit_log (table_name, row_key);
CREATE INDEX idx_audit_changed_brin        ON audit_log USING brin (changed_at);

ANALYZE;
