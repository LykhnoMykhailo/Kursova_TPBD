-- Процедури, транзакції, аудит змін, представлення з INSTEAD OF (за темою ПР5)

-- ---------- Журнал змін (аудит) ----------
-- Хто (користувач застосунку), що (таблиця, ключ, старі/нові значення) і коли змінив.
CREATE TABLE audit_log (
    id         BIGSERIAL PRIMARY KEY,
    table_name VARCHAR(40) NOT NULL,
    row_key    TEXT        NOT NULL,                    -- id або складений ключ «a:b»
    action     VARCHAR(6)  NOT NULL CHECK (action IN ('INSERT','UPDATE','DELETE','FAIL')),
    old_data   JSONB,
    new_data   JSONB,
    user_id    INT REFERENCES app_user(id) ON DELETE SET NULL,
    changed_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Застосунок після входу виконує set_config('app.user_id', …) — так тригери знають, хто діє
CREATE FUNCTION current_app_user() RETURNS INT AS $$
    SELECT NULLIF(current_setting('app.user_id', true), '')::int
$$ LANGUAGE sql STABLE;

-- Універсальний AFTER-тригер аудиту. TG_ARGV — стовпці складеного ключа (для M:N таблиць).
-- Службові й похідні поля (хеш пароля, кешований прапорець is_possible, складність ресурсу,
-- яку рахує тригер зі складу) у журнал не потрапляють.
CREATE FUNCTION audit_changes() RETURNS trigger AS $$
DECLARE
    v_old  jsonb;
    v_new  jsonb;
    v_row  jsonb;
    v_key  text;
    v_skip text[] := ARRAY['password_hash', 'is_possible'];
BEGIN
    IF TG_TABLE_NAME = 'resource' THEN v_skip := array_append(v_skip, 'difficulty'); END IF;
    IF TG_OP <> 'INSERT' THEN v_old := to_jsonb(OLD) - v_skip; END IF;
    IF TG_OP <> 'DELETE' THEN v_new := to_jsonb(NEW) - v_skip; END IF;
    IF TG_OP = 'UPDATE' AND v_old = v_new THEN
        RETURN NULL;                         -- змінились лише службові поля
    END IF;
    v_row := COALESCE(v_new, v_old);
    v_key := CASE WHEN TG_NARGS = 2 THEN concat_ws(':', v_row ->> TG_ARGV[0], v_row ->> TG_ARGV[1])
                  ELSE v_row ->> 'id' END;
    INSERT INTO audit_log(table_name, row_key, action, old_data, new_data, user_id)
    VALUES (TG_TABLE_NAME, v_key, TG_OP, v_old, v_new, current_app_user());
    RETURN NULL;
END $$ LANGUAGE plpgsql;

CREATE TRIGGER trg_audit_recipe AFTER INSERT OR UPDATE OR DELETE ON recipe
FOR EACH ROW EXECUTE FUNCTION audit_changes();
CREATE TRIGGER trg_audit_recipe_component AFTER INSERT OR UPDATE OR DELETE ON recipe_component
FOR EACH ROW EXECUTE FUNCTION audit_changes('recipe_id', 'resource_id');
CREATE TRIGGER trg_audit_resource AFTER INSERT OR UPDATE OR DELETE ON resource
FOR EACH ROW EXECUTE FUNCTION audit_changes();
CREATE TRIGGER trg_audit_resource_supplier AFTER INSERT OR UPDATE OR DELETE ON resource_supplier
FOR EACH ROW EXECUTE FUNCTION audit_changes('resource_id', 'supplier_id');
CREATE TRIGGER trg_audit_supplier AFTER INSERT OR UPDATE OR DELETE ON supplier
FOR EACH ROW EXECUTE FUNCTION audit_changes();
CREATE TRIGGER trg_audit_category AFTER INSERT OR UPDATE OR DELETE ON category
FOR EACH ROW EXECUTE FUNCTION audit_changes();
CREATE TRIGGER trg_audit_domain AFTER INSERT OR UPDATE OR DELETE ON domain
FOR EACH ROW EXECUTE FUNCTION audit_changes();
CREATE TRIGGER trg_audit_app_user AFTER INSERT OR UPDATE OR DELETE ON app_user
FOR EACH ROW EXECUTE FUNCTION audit_changes();

-- ---------- Захист журналів від зміни ----------
-- Журнал руху і журнал аудиту лише доповнюються: виправлення — новим записом (коригуванням).
-- Єдиний виняток — обнулення посилань (ON DELETE SET NULL) при видаленні довідника,
-- наприклад постачальника чи користувача: сам факт руху/зміни при цьому зберігається.
CREATE FUNCTION forbid_journal_change() RETURNS trigger AS $$
DECLARE
    fk CONSTANT text[] := ARRAY['supplier_id', 'user_id', 'recipe_id'];
    k  text;
BEGIN
    IF TG_OP = 'UPDATE' AND (to_jsonb(NEW) - fk) = (to_jsonb(OLD) - fk) THEN
        FOREACH k IN ARRAY fk LOOP
            IF (to_jsonb(NEW) -> k) IS DISTINCT FROM (to_jsonb(OLD) -> k)
               AND (to_jsonb(NEW) ->> k) IS NOT NULL THEN
                RAISE EXCEPTION 'Таблиця % — журнал: посилання можна лише обнулити', TG_TABLE_NAME;
            END IF;
        END LOOP;
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'Таблиця % — журнал: записи не можна змінювати чи видаляти', TG_TABLE_NAME;
END $$ LANGUAGE plpgsql;

CREATE TRIGGER trg_movement_immutable BEFORE UPDATE OR DELETE ON stock_movement
FOR EACH ROW EXECUTE FUNCTION forbid_journal_change();
CREATE TRIGGER trg_audit_immutable BEFORE UPDATE OR DELETE ON audit_log
FOR EACH ROW EXECUTE FUNCTION forbid_journal_change();

-- ---------- Процедура: оформлення замовлення ----------
-- Перевіряє право і стан, потім змінює статус — далі тригер trg_checkout_order списує матеріали.
-- Викликається застосунком у транзакції з точкою збереження: CALL checkout_order_proc(id, user).
CREATE PROCEDURE checkout_order_proc(p_plan INT, p_user INT) AS $$
DECLARE
    v_plan production_plan%ROWTYPE;
    v_role VARCHAR(20);
BEGIN
    SELECT * INTO v_plan FROM production_plan WHERE id = p_plan FOR UPDATE;   -- блокуємо рядок
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Замовлення #% не існує', p_plan;
    END IF;
    IF v_plan.status <> 'draft' THEN
        RAISE EXCEPTION 'Замовлення #% уже має статус «%»', p_plan, v_plan.status;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM plan_item WHERE plan_id = p_plan) THEN
        RAISE EXCEPTION 'Замовлення #% порожнє', p_plan;
    END IF;
    SELECT role INTO v_role FROM app_user WHERE id = p_user AND is_active;
    IF v_role IS NULL OR v_role = 'deliver' THEN
        RAISE EXCEPTION 'Користувач % не може оформлювати замовлення', p_user;
    END IF;
    IF v_role = 'user' AND v_plan.user_id IS DISTINCT FROM p_user THEN
        RAISE EXCEPTION 'Замовлення #% належить іншому користувачу', p_plan;
    END IF;
    UPDATE production_plan SET status = 'done' WHERE id = p_plan;          -- → trg_checkout_order
END $$ LANGUAGE plpgsql;

-- ---------- Процедура: пакетне надходження ----------
-- p_items = [{"resource_id": 1, "quantity": 10}, …]. Кожна позиція обробляється в окремому
-- підблоці BEGIN … EXCEPTION, тобто в неявній точці збереження (SAVEPOINT): помилкова позиція
-- відкочується, решта приймається. Повертає кількість прийнятих і перелік відхилених позицій.
CREATE PROCEDURE receive_delivery(p_warehouse INT, p_supplier INT, p_user INT, p_items JSONB, p_comment TEXT,
                                  INOUT p_accepted INT DEFAULT 0, INOUT p_rejected TEXT DEFAULT NULL)
AS $$
DECLARE
    it       RECORD;
    v_name   TEXT;
    v_domain INT;
BEGIN
    p_accepted := 0;
    SELECT domain_id INTO v_domain FROM warehouse WHERE id = p_warehouse;
    FOR it IN SELECT (e ->> 'resource_id')::int AS rid, (e ->> 'quantity')::numeric AS qty
              FROM jsonb_array_elements(p_items) e LOOP
        BEGIN
            IF it.qty IS NULL OR it.qty <= 0 THEN
                RAISE EXCEPTION 'кількість має бути більшою за 0';
            END IF;
            IF NOT EXISTS (SELECT 1 FROM resource WHERE id = it.rid AND domain_id = v_domain) THEN
                RAISE EXCEPTION 'ресурс не належить модулю складу';
            END IF;
            INSERT INTO stock_movement(warehouse_id, resource_id, user_id, supplier_id, type, quantity, comment)
            VALUES (p_warehouse, it.rid, p_user, p_supplier, 'income', it.qty, COALESCE(p_comment, 'Надходження'));
            p_accepted := p_accepted + 1;
        EXCEPTION WHEN OTHERS THEN                 -- відкат лише цієї позиції
            SELECT name INTO v_name FROM resource WHERE id = it.rid;
            p_rejected := concat_ws('; ', p_rejected, COALESCE(v_name, '#' || it.rid) || ' — ' || SQLERRM);
        END;
    END LOOP;
END $$ LANGUAGE plpgsql;

-- ---------- Представлення з INSTEAD OF ----------
-- Огляд залишків з назвами. Через нього можна змінити лише мінімальний залишок;
-- сам залишок змінюється тільки рухом у журналі (stock_movement).
-- cur_difficulty — поточна складність залишку: найменша серед партій, що лишились (найлегші йдуть першими);
-- lots_info — розклад залишку по компаніях (для підказки).
CREATE VIEW v_stock_overview AS
SELECT s.warehouse_id, w.name AS warehouse, w.domain_id,
       s.resource_id, r.name AS resource, r.difficulty, u.code AS unit,
       s.quantity, s.min_quantity, (s.quantity < s.min_quantity) AS below_min,
       lots.cur_difficulty, lots.lots_info
FROM stock s
JOIN warehouse w ON w.id = s.warehouse_id
JOIN resource r  ON r.id = s.resource_id
JOIN unit u      ON u.id = r.unit_id
LEFT JOIN LATERAL (
    SELECT MIN(g.difficulty) AS cur_difficulty,
           string_agg(g.label || ': ' || trim_scale(g.qty) || ' (складн. ' || COALESCE(g.difficulty::text, '—') || ')',
                      '; ' ORDER BY g.difficulty NULLS LAST, g.label) AS lots_info
    FROM (SELECT COALESCE(sp.name, 'невідомо') AS label, l.difficulty, SUM(l.quantity_left) AS qty
          FROM stock_lot l
          LEFT JOIN supplier sp ON sp.id = l.supplier_id
          WHERE l.warehouse_id = s.warehouse_id AND l.resource_id = s.resource_id AND l.quantity_left > 0
          GROUP BY COALESCE(sp.name, 'невідомо'), l.difficulty) g
) lots ON TRUE;

CREATE FUNCTION v_stock_overview_update() RETURNS trigger AS $$
BEGIN
    IF NEW.quantity IS DISTINCT FROM OLD.quantity THEN
        RAISE EXCEPTION 'Залишок змінюється лише через журнал руху ресурсів';
    END IF;
    IF NEW.min_quantity IS NULL OR NEW.min_quantity < 0 THEN
        RAISE EXCEPTION 'Мінімальний залишок не може бути від’ємним';
    END IF;
    UPDATE stock SET min_quantity = NEW.min_quantity
     WHERE warehouse_id = OLD.warehouse_id AND resource_id = OLD.resource_id;
    RETURN NEW;
END $$ LANGUAGE plpgsql;

CREATE TRIGGER trg_v_stock_overview INSTEAD OF UPDATE ON v_stock_overview
FOR EACH ROW EXECUTE FUNCTION v_stock_overview_update();
