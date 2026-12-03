-- Збірка замовлень: скільки можна зробити, кошик, оформлення, прапорець «можливий»
-- Замовлення = production_plan (status 'draft' = кошик, 'done' = оформлено),
-- позиції замовлення = plan_item (ресурс-результат рецепта і кількість).
-- Наявність = сума по всіх складах. Проміжні вироби розкриваються до сировини
-- на будь-яку глибину: спершу береться те, що є на складі, решта виготовляється.

-- Кешований прапорець: чи можна зараз зробити хоча б 1 одиницю за рецептом
ALTER TABLE recipe ADD COLUMN is_possible BOOLEAN NOT NULL DEFAULT FALSE;

CREATE VIEW stock_total AS
SELECT s.resource_id, SUM(s.quantity) AS quantity
FROM stock s GROUP BY s.resource_id;

-- Допоміжне: додати x до значення ключа k у jsonb-мапі {resource_id: кількість}
CREATE FUNCTION jadd(j jsonb, k INT, x NUMERIC) RETURNS jsonb
LANGUAGE sql IMMUTABLE AS $$
    SELECT j || jsonb_build_object(k::text, COALESCE((j ->> k::text)::numeric, 0) + x)
$$;

-- Розподіл матеріалів під набір виробів p_items = {"resource_id": кількість, ...}.
-- Вироби верхнього рівня завжди виготовляються; проміжні — спершу зі складу.
-- Повертає, скільки кожного ресурсу буде взято зі складу і скільки не вистачає.
CREATE FUNCTION allocate(p_items jsonb)
RETURNS TABLE(res_id INT, used_qty NUMERIC, shortage_qty NUMERIC) AS $$
DECLARE
    need  jsonb := '{}';
    used  jsonb := '{}';
    short jsonb := '{}';
    avail jsonb;
    it RECORD; node RECORD; comp RECORD;
    v_recipe INT; v_out NUMERIC;
    d NUMERIC; a NUMERIC; u NUMERIC;
BEGIN
    SELECT COALESCE(jsonb_object_agg(st.resource_id, st.quantity), '{}')
      INTO avail FROM stock_total st;

    -- 1. Вироби верхнього рівня розкладаються на складники
    FOR it IN SELECT e.key::int AS rid, e.value::numeric AS q FROM jsonb_each_text(p_items) e LOOP
        CONTINUE WHEN it.q <= 0;
        SELECT r.id, r.output_qty INTO v_recipe, v_out
          FROM recipe r WHERE r.output_resource_id = it.rid AND r.is_default;
        IF NOT FOUND THEN
            short := jadd(short, it.rid, it.q);       -- немає рецепта — виготовити неможливо
            CONTINUE;
        END IF;
        FOR comp IN SELECT rc.resource_id, rc.quantity FROM recipe_component rc
                    WHERE rc.recipe_id = v_recipe LOOP
            need := jadd(need, comp.resource_id, CEIL(it.q / v_out) * comp.quantity);
        END LOOP;
    END LOOP;

    -- 2. Обхід дерева в топологічному порядку: батьківський виріб завжди
    --    обробляється раніше за свої складники (за найдовшою глибиною від кореня)
    FOR node IN
        WITH RECURSIVE down AS (
            SELECT rc.resource_id AS rid, 1 AS depth
            FROM jsonb_object_keys(p_items) k
            JOIN recipe r            ON r.output_resource_id = k::int AND r.is_default
            JOIN recipe_component rc ON rc.recipe_id = r.id
            UNION ALL
            SELECT rc.resource_id, down.depth + 1
            FROM down
            JOIN recipe r            ON r.output_resource_id = down.rid AND r.is_default
            JOIN recipe_component rc ON rc.recipe_id = r.id
            WHERE down.depth < 50
        )
        SELECT down.rid, MAX(down.depth) AS depth FROM down GROUP BY down.rid ORDER BY 2
    LOOP
        d := COALESCE((need ->> node.rid::text)::numeric, 0);
        CONTINUE WHEN d <= 0;
        a := COALESCE((avail ->> node.rid::text)::numeric, 0);
        u := LEAST(a, d);
        IF u > 0 THEN
            used  := jadd(used,  node.rid,  u);
            avail := jadd(avail, node.rid, -u);
            d := d - u;
        END IF;
        CONTINUE WHEN d <= 0;
        SELECT r.id, r.output_qty INTO v_recipe, v_out
          FROM recipe r WHERE r.output_resource_id = node.rid AND r.is_default;
        IF FOUND THEN                                  -- проміжний виріб: виготовляємо решту
            FOR comp IN SELECT rc.resource_id, rc.quantity FROM recipe_component rc
                        WHERE rc.recipe_id = v_recipe LOOP
                need := jadd(need, comp.resource_id, CEIL(d / v_out) * comp.quantity);
            END LOOP;
        ELSE                                           -- сировина: нестача
            short := jadd(short, node.rid, d);
        END IF;
    END LOOP;

    RETURN QUERY
    SELECT k::int,
           COALESCE((used  ->> k)::numeric, 0),
           COALESCE((short ->> k)::numeric, 0)
    FROM jsonb_object_keys(used || short) k;
END $$ LANGUAGE plpgsql STABLE;

-- Чи вистачає матеріалів на набір виробів
CREATE FUNCTION is_feasible(p_items jsonb) RETURNS BOOLEAN AS $$
    SELECT NOT EXISTS (SELECT 1 FROM allocate(p_items) a WHERE a.shortage_qty > 0)
$$ LANGUAGE sql STABLE;

-- Скільки ще одиниць p_res можна додати до кошика p_cart (двійковий пошук)
CREATE FUNCTION max_extra(p_res INT, p_cart jsonb DEFAULT '{}') RETURNS INT AS $$
DECLARE
    lo INT := 0; hi INT := 1; m INT;
    cap CONSTANT INT := 1000000;
BEGIN
    IF NOT is_feasible(p_cart) THEN RETURN 0; END IF;
    WHILE hi <= cap AND is_feasible(jadd(p_cart, p_res, hi)) LOOP
        lo := hi; hi := hi * 2;
    END LOOP;
    IF hi > cap THEN RETURN lo; END IF;
    WHILE hi - lo > 1 LOOP
        m := (lo + hi) / 2;
        IF is_feasible(jadd(p_cart, p_res, m)) THEN lo := m; ELSE hi := m; END IF;
    END LOOP;
    RETURN lo;
END $$ LANGUAGE plpgsql STABLE;

-- Вміст кошика (замовлення) у вигляді jsonb-мапи
CREATE FUNCTION order_items(p_plan INT) RETURNS jsonb AS $$
    SELECT COALESCE(jsonb_object_agg(pi.resource_id, pi.quantity), '{}')
    FROM plan_item pi WHERE pi.plan_id = p_plan
$$ LANGUAGE sql STABLE;

-- Режим «максимальна кількість»: для кожного рецепта модуля — скільки вже в кошику
-- і скільки ще можна додати з урахуванням того, що вже зарезервовано кошиком
CREATE FUNCTION craft_options(p_plan INT)
RETURNS TABLE(recipe_id INT, resource_id INT, resource_name VARCHAR,
              in_cart NUMERIC, can_add INT, is_possible BOOLEAN) AS $$
    SELECT r.id, res.id, res.name,
           COALESCE(pi.quantity, 0),
           max_extra(res.id, order_items(p_plan)),
           r.is_possible
    FROM production_plan p
    JOIN resource res ON res.domain_id = p.domain_id
    JOIN recipe r     ON r.output_resource_id = res.id AND r.is_default
    LEFT JOIN plan_item pi ON pi.plan_id = p.id AND pi.resource_id = res.id
    WHERE p.id = p_plan
    ORDER BY res.name
$$ LANGUAGE sql STABLE;

-- Оформлення замовлення (draft -> done): перевірка і списання матеріалів через журнал
-- План відбору партій: з яких партій (по ВСІХ складах) буде взято p_qty ресурсу.
-- Найефективніші екземпляри — спершу найлегші партії, за однакової складності — старіші.
-- Нарощувальна сума (віконна функція SUM … OVER) відсікає партії, які вже не потрібні.
CREATE FUNCTION lot_plan(p_res INT, p_qty NUMERIC)
RETURNS TABLE(lot_id BIGINT, wh_id INT, sup_id INT, lot_difficulty SMALLINT, take NUMERIC) AS $$
    SELECT o.id, o.warehouse_id, o.supplier_id, o.difficulty,
           LEAST(o.quantity_left, p_qty - (o.cum - o.quantity_left))
    FROM (SELECT l.id, l.warehouse_id, l.supplier_id, l.difficulty, l.quantity_left,
                 SUM(l.quantity_left) OVER (ORDER BY l.difficulty ASC NULLS LAST, l.id) AS cum
          FROM stock_lot l
          WHERE l.resource_id = p_res AND l.quantity_left > 0) o
    WHERE o.cum - o.quantity_left < p_qty
    ORDER BY o.difficulty ASC NULLS LAST, o.id
$$ LANGUAGE sql STABLE;

CREATE FUNCTION checkout_order() RETURNS trigger AS $$
DECLARE
    v_items jsonb := order_items(NEW.id);
    v_missing TEXT;
    a RECORD; w RECORD;
BEGIN
    SELECT string_agg(res.name || ' (' || al.shortage_qty || ')', ', ')
      INTO v_missing
      FROM allocate(v_items) al JOIN resource res ON res.id = al.res_id
     WHERE al.shortage_qty > 0;
    IF v_missing IS NOT NULL THEN
        RAISE EXCEPTION 'Замовлення #% неможливе, не вистачає: %', NEW.id, v_missing;
    END IF;

    -- Для кожного ресурсу — план найлегших партій по всіх складах; на кожен склад один запис витрати.
    -- Усередині складу lot_apply() знімає партії в тому ж порядку, тож списуються саме заплановані партії.
    FOR a IN SELECT * FROM allocate(v_items) al WHERE al.used_qty > 0 LOOP
        FOR w IN SELECT p.wh_id, SUM(p.take) AS qty FROM lot_plan(a.res_id, a.used_qty) p
                 GROUP BY p.wh_id ORDER BY MIN(p.lot_difficulty) NULLS LAST LOOP
            INSERT INTO stock_movement(warehouse_id, resource_id, user_id, type, quantity, comment)
            VALUES (w.wh_id, a.res_id, NEW.user_id, 'consume', -w.qty, 'Замовлення #' || NEW.id);
        END LOOP;
    END LOOP;
    RETURN NEW;
END $$ LANGUAGE plpgsql;

CREATE TRIGGER trg_checkout_order
BEFORE UPDATE OF status ON production_plan
FOR EACH ROW WHEN (OLD.status = 'draft' AND NEW.status = 'done')
EXECUTE FUNCTION checkout_order();

-- Рецепти, у дереві яких (на будь-якій глибині) є ресурс p_res
CREATE FUNCTION recipes_using(p_res INT) RETURNS TABLE(recipe_id INT) AS $$
    WITH RECURSIVE up AS (
        SELECT rc.recipe_id FROM recipe_component rc WHERE rc.resource_id = p_res
        UNION
        SELECT rc.recipe_id
        FROM up
        JOIN recipe r            ON r.id = up.recipe_id AND r.is_default
        JOIN recipe_component rc ON rc.resource_id = r.output_resource_id
    )
    SELECT up.recipe_id FROM up
$$ LANGUAGE sql STABLE;

-- Повний перерахунок прапорця (початкове заповнення / після імпорту)
CREATE FUNCTION refresh_recipe_flags() RETURNS INT AS $$
    WITH upd AS (
        UPDATE recipe r SET is_possible = is_feasible(jsonb_build_object(r.output_resource_id, 1))
        RETURNING 1
    ) SELECT COUNT(*)::int FROM upd
$$ LANGUAGE sql;

-- Тригер на залишки: перевіряються лише ті рецепти, стан яких міг змінитися.
--   надходження (+): лише рецепти з цим ресурсом, позначені НЕМОЖЛИВИМИ
--                    (можливі від надходження не стануть неможливими — пропускаємо);
--   витрата (-):     лише рецепти з цим ресурсом, позначені МОЖЛИВИМИ.
CREATE FUNCTION stock_update_flags() RETURNS trigger AS $$
DECLARE
    v_res   INT;
    v_delta NUMERIC;
BEGIN
    IF TG_OP = 'INSERT' THEN
        v_res := NEW.resource_id; v_delta := NEW.quantity;
    ELSIF TG_OP = 'UPDATE' THEN
        v_res := NEW.resource_id; v_delta := NEW.quantity - OLD.quantity;
    ELSE
        v_res := OLD.resource_id; v_delta := -OLD.quantity;
    END IF;
    IF v_delta = 0 THEN RETURN NULL; END IF;

    UPDATE recipe r
       SET is_possible = is_feasible(jsonb_build_object(r.output_resource_id, 1))
     WHERE r.id IN (SELECT u.recipe_id FROM recipes_using(v_res) u)
       AND r.is_possible = (v_delta < 0);
    RETURN NULL;
END $$ LANGUAGE plpgsql;

CREATE TRIGGER trg_stock_flags
AFTER INSERT OR UPDATE OF quantity OR DELETE ON stock
FOR EACH ROW EXECUTE FUNCTION stock_update_flags();

-- Тригер на склад рецепта: змінився рецепт — перераховуємо його і всі рецепти,
-- куди його результат входить як проміжний виріб
CREATE FUNCTION recipe_change_flags() RETURNS trigger AS $$
DECLARE
    v_recipe INT;
    v_out    INT;
BEGIN
    IF TG_OP = 'DELETE' THEN v_recipe := OLD.recipe_id; ELSE v_recipe := NEW.recipe_id; END IF;
    SELECT r.output_resource_id INTO v_out FROM recipe r WHERE r.id = v_recipe;
    UPDATE recipe r
       SET is_possible = is_feasible(jsonb_build_object(r.output_resource_id, 1))
     WHERE r.id = v_recipe
        OR r.id IN (SELECT u.recipe_id FROM recipes_using(v_out) u);
    RETURN NULL;
END $$ LANGUAGE plpgsql;

CREATE TRIGGER trg_recipe_flags
AFTER INSERT OR UPDATE OR DELETE ON recipe_component
FOR EACH ROW EXECUTE FUNCTION recipe_change_flags();

SELECT refresh_recipe_flags();
