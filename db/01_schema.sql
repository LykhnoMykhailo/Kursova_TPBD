-- Система обліку ресурсів: схема БД (PostgreSQL 16)
-- Модульність: кожна сфера (будівництво, ресторан, гра...) = запис у domain.
-- Специфічні для сфери властивості ресурсу описуються в attribute_def,
-- а значення зберігаються в resource.attrs (JSONB).

CREATE TABLE app_user (
    id            SERIAL PRIMARY KEY,
    username      VARCHAR(50)  NOT NULL UNIQUE,
    password_hash VARCHAR(255) NOT NULL,
    -- user        — лише збирання замовлень
    -- deliver     — лише надходження на склад
    -- admin       — усе вище + розробка рецептів, ресурси, категорії (у режимі редагування)
    -- super_admin — усе + видалення, модулі, користувачі
    role          VARCHAR(20)  NOT NULL DEFAULT 'user'
                  CHECK (role IN ('user','deliver','admin','super_admin')),
    is_active     BOOLEAN      NOT NULL DEFAULT TRUE,     -- FALSE = обліковий запис заблоковано
    created_at    TIMESTAMPTZ  NOT NULL DEFAULT now()
);

CREATE TABLE domain (                       -- модуль / сфера застосування
    id          SERIAL PRIMARY KEY,
    code        VARCHAR(30)  NOT NULL UNIQUE,
    name        VARCHAR(100) NOT NULL,
    description TEXT
);

CREATE TABLE unit (                         -- одиниці виміру
    id   SERIAL PRIMARY KEY,
    code VARCHAR(10) NOT NULL UNIQUE,
    name VARCHAR(50) NOT NULL,
    kind VARCHAR(20) NOT NULL CHECK (kind IN ('count','mass','volume','length','area','time'))
);

CREATE TABLE category (                     -- ієрархічні категорії в межах модуля
    id        SERIAL PRIMARY KEY,
    domain_id INT NOT NULL REFERENCES domain(id) ON DELETE CASCADE,
    parent_id INT REFERENCES category(id) ON DELETE SET NULL,
    name      VARCHAR(100) NOT NULL,
    UNIQUE (domain_id, name)
);

CREATE TABLE attribute_def (                -- додаткові поля для ресурсів модуля
    id        SERIAL PRIMARY KEY,
    domain_id INT NOT NULL REFERENCES domain(id) ON DELETE CASCADE,
    code      VARCHAR(30)  NOT NULL,
    name      VARCHAR(100) NOT NULL,
    data_type VARCHAR(10)  NOT NULL CHECK (data_type IN ('number','text','bool')),
    unit_id   INT REFERENCES unit(id),
    UNIQUE (domain_id, code)
);

CREATE TABLE resource (                     -- ресурс: сировина, напівфабрикат, виріб
    id          SERIAL PRIMARY KEY,
    domain_id   INT NOT NULL REFERENCES domain(id) ON DELETE CASCADE,
    category_id INT REFERENCES category(id) ON DELETE SET NULL,
    unit_id     INT NOT NULL REFERENCES unit(id),
    name        VARCHAR(150) NOT NULL,
    description TEXT,
    attrs       JSONB NOT NULL DEFAULT '{}',
    -- складність здобуття 1 (поруч, дешево) … 10 (далеко, дорого) — НЕ вводиться вручну:
    -- найменша складність серед партій на складах — найлегші екземпляри, які підуть у роботу першими
    -- (тригер trg_lot_difficulty); NULL — на складах немає
    difficulty  SMALLINT CHECK (difficulty BETWEEN 1 AND 10),
    UNIQUE (domain_id, name)
);

CREATE TABLE supplier (                     -- постачальник / джерело ресурсів (фірма, кар'єр, ферма)
    id        SERIAL PRIMARY KEY,
    domain_id INT NOT NULL REFERENCES domain(id) ON DELETE CASCADE,
    name      VARCHAR(100) NOT NULL,
    contact   VARCHAR(150),                     -- телефон / e-mail / контактна особа
    address   VARCHAR(255),
    notes     TEXT,
    UNIQUE (domain_id, name)
);

CREATE TABLE resource_supplier (            -- хто що постачає (M:N ресурс-постачальник)
    resource_id INT NOT NULL REFERENCES resource(id) ON DELETE CASCADE,
    supplier_id INT NOT NULL REFERENCES supplier(id) ON DELETE CASCADE,
    difficulty  SMALLINT NOT NULL CHECK (difficulty BETWEEN 1 AND 10),  -- складність здобуття в цього постачальника
    price       NUMERIC(12,2) CHECK (price >= 0),                       -- ціна за одиницю ресурсу
    PRIMARY KEY (resource_id, supplier_id)
);


CREATE TABLE station (                      -- обладнання / робоче місце (піч, бетонозмішувач, казан)
    id        SERIAL PRIMARY KEY,
    domain_id INT NOT NULL REFERENCES domain(id) ON DELETE CASCADE,
    name      VARCHAR(100) NOT NULL,
    UNIQUE (domain_id, name)
);

CREATE TABLE recipe (                       -- рецепт / техкарта / специфікація
    id                 SERIAL PRIMARY KEY,
    output_resource_id INT NOT NULL REFERENCES resource(id) ON DELETE CASCADE,
    output_qty         NUMERIC(12,3) NOT NULL DEFAULT 1 CHECK (output_qty > 0),
    station_id         INT REFERENCES station(id) ON DELETE SET NULL,
    duration_min       NUMERIC(8,2),
    is_default         BOOLEAN NOT NULL DEFAULT TRUE,
    notes              TEXT
);
-- для кожного ресурсу лише один рецепт «за замовчуванням»
CREATE UNIQUE INDEX recipe_one_default ON recipe(output_resource_id) WHERE is_default;

CREATE TABLE recipe_component (             -- склад рецепта (M:N ресурс-рецепт)
    recipe_id   INT NOT NULL REFERENCES recipe(id) ON DELETE CASCADE,
    resource_id INT NOT NULL REFERENCES resource(id),
    quantity    NUMERIC(12,3) NOT NULL CHECK (quantity > 0),
    PRIMARY KEY (recipe_id, resource_id)
);

-- Тригер: заборона циклів у дереві рецептів (ресурс не може прямо чи
-- опосередковано входити до складу самого себе)
CREATE FUNCTION check_recipe_cycle() RETURNS trigger AS $$
DECLARE
    v_output INT;
BEGIN
    SELECT output_resource_id INTO v_output FROM recipe WHERE id = NEW.recipe_id;
    IF EXISTS (
        WITH RECURSIVE sub AS (
            SELECT NEW.resource_id AS rid
            UNION
            SELECT rc.resource_id
            FROM sub
            JOIN recipe r            ON r.output_resource_id = sub.rid AND r.is_default
            JOIN recipe_component rc ON rc.recipe_id = r.id
        )
        SELECT 1 FROM sub WHERE rid = v_output
    ) THEN
        RAISE EXCEPTION 'Цикл у рецепті: ресурс % входить до складу самого себе', v_output;
    END IF;
    RETURN NEW;
END $$ LANGUAGE plpgsql;

CREATE TRIGGER trg_recipe_cycle BEFORE INSERT OR UPDATE ON recipe_component
FOR EACH ROW EXECUTE FUNCTION check_recipe_cycle();

CREATE TABLE warehouse (                    -- склад / локація / сховище
    id        SERIAL PRIMARY KEY,
    domain_id INT NOT NULL REFERENCES domain(id) ON DELETE CASCADE,
    name      VARCHAR(100) NOT NULL,
    address   VARCHAR(255),
    UNIQUE (domain_id, name)
);

CREATE TABLE stock (                        -- поточні залишки
    warehouse_id INT NOT NULL REFERENCES warehouse(id) ON DELETE CASCADE,
    resource_id  INT NOT NULL REFERENCES resource(id) ON DELETE CASCADE,
    quantity     NUMERIC(12,3) NOT NULL DEFAULT 0 CHECK (quantity >= 0),
    min_quantity NUMERIC(12,3) NOT NULL DEFAULT 0,
    PRIMARY KEY (warehouse_id, resource_id)
);

CREATE TABLE stock_movement (               -- журнал руху ресурсів
    id           BIGSERIAL PRIMARY KEY,
    warehouse_id INT NOT NULL REFERENCES warehouse(id),
    resource_id  INT NOT NULL REFERENCES resource(id),
    user_id      INT REFERENCES app_user(id) ON DELETE SET NULL,
    recipe_id    INT REFERENCES recipe(id) ON DELETE SET NULL,
    supplier_id  INT REFERENCES supplier(id) ON DELETE SET NULL,   -- від кого надійшло (для 'income')
    type        VARCHAR(12) NOT NULL CHECK (type IN ('income','consume','produce','writeoff','adjust')),
    quantity     NUMERIC(12,3) NOT NULL,          -- зі знаком: + надходження, - витрата
    comment      TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ON stock_movement(resource_id, created_at);

-- Партії: кожне надходження — окрема партія з міткою компанії та складністю на момент поставки.
-- Витрата знімає кількість з партій, починаючи з найлегших; поточна складність залишку —
-- найбільша складність серед партій, що лишились (див. v_stock_overview).
CREATE TABLE stock_lot (
    id            BIGSERIAL PRIMARY KEY,
    warehouse_id  INT NOT NULL REFERENCES warehouse(id) ON DELETE CASCADE,
    resource_id   INT NOT NULL REFERENCES resource(id) ON DELETE CASCADE,
    supplier_id   INT REFERENCES supplier(id) ON DELETE SET NULL,  -- NULL — невідомо (коригування, старі дані)
    difficulty    SMALLINT CHECK (difficulty BETWEEN 1 AND 10),     -- знімок складності пропозиції
    quantity_in   NUMERIC(12,3) NOT NULL CHECK (quantity_in > 0),
    quantity_left NUMERIC(12,3) NOT NULL CHECK (quantity_left >= 0),
    movement_id   BIGINT REFERENCES stock_movement(id),
    received_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (quantity_left <= quantity_in)
);
CREATE INDEX idx_lot_open ON stock_lot (warehouse_id, resource_id, difficulty) WHERE quantity_left > 0;
CREATE INDEX idx_lot_resource_open ON stock_lot (resource_id) WHERE quantity_left > 0;

-- Тригер: складність ресурсу = найменша складність серед партій, що лишились на всіх складах
-- (NULL — ресурсу на складах немає або всі партії «невідомо»)
CREATE FUNCTION sync_resource_difficulty() RETURNS trigger AS $$
DECLARE
    v_res INT;
    v_new SMALLINT;
BEGIN
    IF TG_OP = 'DELETE' THEN v_res := OLD.resource_id; ELSE v_res := NEW.resource_id; END IF;
    SELECT MIN(difficulty) INTO v_new FROM stock_lot WHERE resource_id = v_res AND quantity_left > 0;
    UPDATE resource SET difficulty = v_new WHERE id = v_res AND difficulty IS DISTINCT FROM v_new;
    RETURN NULL;
END $$ LANGUAGE plpgsql;

CREATE TRIGGER trg_lot_difficulty
AFTER INSERT OR UPDATE OF quantity_left OR DELETE ON stock_lot
FOR EACH ROW EXECUTE FUNCTION sync_resource_difficulty();

-- Тригер: надходження приймається лише від компанії, яка постачає цей ресурс
CREATE FUNCTION check_income_supplier() RETURNS trigger AS $$
DECLARE
    v_sup TEXT;
    v_res TEXT;
BEGIN
    IF NEW.type = 'income' THEN
        IF NEW.supplier_id IS NULL THEN
            RAISE EXCEPTION 'Надходження приймається лише від компанії-постачальника';
        END IF;
        IF NOT EXISTS (SELECT 1 FROM resource_supplier
                       WHERE resource_id = NEW.resource_id AND supplier_id = NEW.supplier_id) THEN
            SELECT name INTO v_sup FROM supplier WHERE id = NEW.supplier_id;
            SELECT name INTO v_res FROM resource WHERE id = NEW.resource_id;
            RAISE EXCEPTION 'Компанія «%» не постачає «%»', v_sup, v_res;
        END IF;
    END IF;
    RETURN NEW;
END $$ LANGUAGE plpgsql;

CREATE TRIGGER trg_income_supplier BEFORE INSERT ON stock_movement
FOR EACH ROW EXECUTE FUNCTION check_income_supplier();

-- Рух партій: «+» створює партію, «−» знімає кількість спершу з найлегших партій
CREATE FUNCTION lot_apply(p_wh INT, p_res INT, p_sup INT, p_qty NUMERIC, p_mov BIGINT) RETURNS void AS $$
DECLARE
    v_left NUMERIC;
    v_take NUMERIC;
    lot    RECORD;
BEGIN
    IF p_qty > 0 THEN
        INSERT INTO stock_lot(warehouse_id, resource_id, supplier_id, difficulty, quantity_in, quantity_left, movement_id)
        VALUES (p_wh, p_res, p_sup,
                (SELECT rs.difficulty FROM resource_supplier rs
                  WHERE rs.resource_id = p_res AND rs.supplier_id = p_sup),
                p_qty, p_qty, p_mov);
    ELSIF p_qty < 0 THEN
        v_left := -p_qty;
        FOR lot IN SELECT id, quantity_left FROM stock_lot
                   WHERE warehouse_id = p_wh AND resource_id = p_res AND quantity_left > 0
                   ORDER BY difficulty ASC NULLS LAST, id           -- спершу найлегші, далі старіші
                   FOR UPDATE LOOP
            v_take := LEAST(v_left, lot.quantity_left);
            UPDATE stock_lot SET quantity_left = quantity_left - v_take WHERE id = lot.id;
            v_left := v_left - v_take;
            EXIT WHEN v_left <= 0;
        END LOOP;
        IF v_left > 0 THEN
            RAISE EXCEPTION 'Партій на складі не вистачає для списання (бракує %)', v_left;
        END IF;
    END IF;
END $$ LANGUAGE plpgsql;

-- Тригер: права на рух ресурсів за роллю користувача (бізнес-правило на рівні БД)
--   deliver може лише приймати надходження, user — лише витрачати (через оформлення замовлення)
CREATE FUNCTION check_movement_role() RETURNS trigger AS $$
DECLARE
    v_role VARCHAR(20);
BEGIN
    SELECT role INTO v_role FROM app_user WHERE id = NEW.user_id;
    IF v_role = 'deliver' AND NEW.type <> 'income' THEN
        RAISE EXCEPTION 'Роль deliver може лише приймати надходження на склад';
    ELSIF v_role = 'user' AND NEW.type <> 'consume' THEN
        RAISE EXCEPTION 'Роль user може лише збирати замовлення';
    END IF;
    RETURN NEW;
END $$ LANGUAGE plpgsql;

CREATE TRIGGER trg_movement_role BEFORE INSERT ON stock_movement
FOR EACH ROW EXECUTE FUNCTION check_movement_role();

-- Тригер: кожен запис у журналі автоматично оновлює залишок
CREATE FUNCTION apply_movement() RETURNS trigger AS $$
-- (INSERT ... ON CONFLICT тут не підходить: CHECK (quantity >= 0) перевіряється
--  на рядку вставки ще до розв'язання конфлікту, і будь-яка витрата падала б)
BEGIN
    UPDATE stock SET quantity = quantity + NEW.quantity
     WHERE warehouse_id = NEW.warehouse_id AND resource_id = NEW.resource_id;
    IF NOT FOUND THEN
        IF NEW.quantity < 0 THEN
            RAISE EXCEPTION 'На складі % немає ресурсу %, списати неможливо',
                NEW.warehouse_id, NEW.resource_id;
        END IF;
        INSERT INTO stock(warehouse_id, resource_id, quantity)
        VALUES (NEW.warehouse_id, NEW.resource_id, NEW.quantity);
    END IF;
    PERFORM lot_apply(NEW.warehouse_id, NEW.resource_id, NEW.supplier_id, NEW.quantity, NEW.id);  -- партії
    RETURN NEW;
END $$ LANGUAGE plpgsql;

CREATE TRIGGER trg_apply_movement AFTER INSERT ON stock_movement
FOR EACH ROW EXECUTE FUNCTION apply_movement();

-- Рекурсивний розрахунок: скільки БАЗОВИХ ресурсів треба на qty одиниць виробу
CREATE FUNCTION calc_raw_needs(p_resource INT, p_qty NUMERIC)
RETURNS TABLE(resource_id INT, resource_name VARCHAR, unit VARCHAR, quantity NUMERIC) AS $$
    WITH RECURSIVE tree AS (
        SELECT p_resource AS rid, p_qty::NUMERIC AS qty, 0 AS depth
        UNION ALL
        SELECT rc.resource_id, t.qty * rc.quantity / r.output_qty, t.depth + 1
        FROM tree t
        JOIN recipe r            ON r.output_resource_id = t.rid AND r.is_default
        JOIN recipe_component rc ON rc.recipe_id = r.id
        WHERE t.depth < 20
    )
    SELECT res.id, res.name, u.code, ROUND(SUM(t.qty), 3)
    FROM tree t
    JOIN resource res ON res.id = t.rid
    JOIN unit u ON u.id = res.unit_id
    WHERE NOT EXISTS (SELECT 1 FROM recipe r WHERE r.output_resource_id = t.rid AND r.is_default)
    GROUP BY res.id, res.name, u.code
    ORDER BY res.name;
$$ LANGUAGE sql STABLE;

-- Подання: ресурси, яких менше за мінімум
CREATE VIEW low_stock AS
SELECT w.name AS warehouse, r.name AS resource, s.quantity, s.min_quantity
FROM stock s JOIN warehouse w ON w.id = s.warehouse_id JOIN resource r ON r.id = s.resource_id
WHERE s.quantity < s.min_quantity;

-- План виробництва (у таблиці — рядок «Кількість»)
CREATE TABLE production_plan (
    id         SERIAL PRIMARY KEY,
    domain_id  INT NOT NULL REFERENCES domain(id) ON DELETE CASCADE,
    user_id    INT REFERENCES app_user(id) ON DELETE SET NULL,
    name       VARCHAR(100) NOT NULL,
    status     VARCHAR(12) NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','done','cancelled')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE plan_item (
    plan_id     INT NOT NULL REFERENCES production_plan(id) ON DELETE CASCADE,
    resource_id INT NOT NULL REFERENCES resource(id),
    quantity    NUMERIC(12,3) NOT NULL CHECK (quantity > 0),
    PRIMARY KEY (plan_id, resource_id)
);

-- Потреба за планом: усі ресурси дерева рецептів, наявність на складах і нестача
CREATE FUNCTION plan_needs(p_plan INT)
RETURNS TABLE(resource_id INT, resource_name VARCHAR, unit VARCHAR, is_raw BOOLEAN,
              required NUMERIC, in_stock NUMERIC, shortage NUMERIC) AS $$
    WITH RECURSIVE tree AS (
        SELECT pi.resource_id AS rid, pi.quantity::NUMERIC AS qty, 0 AS depth
        FROM plan_item pi WHERE pi.plan_id = p_plan
        UNION ALL
        SELECT rc.resource_id, t.qty * rc.quantity / r.output_qty, t.depth + 1
        FROM tree t
        JOIN recipe r            ON r.output_resource_id = t.rid AND r.is_default
        JOIN recipe_component rc ON rc.recipe_id = r.id
        WHERE t.depth < 20
    ), need AS (
        SELECT rid, SUM(qty) AS qty FROM tree WHERE depth > 0 GROUP BY rid
    )
    SELECT res.id, res.name, u.code,
           NOT EXISTS (SELECT 1 FROM recipe r WHERE r.output_resource_id = res.id AND r.is_default),
           ROUND(n.qty, 3),
           COALESCE(st.qty, 0),
           GREATEST(ROUND(n.qty, 3) - COALESCE(st.qty, 0), 0)
    FROM need n
    JOIN resource res ON res.id = n.rid
    JOIN unit u ON u.id = res.unit_id
    LEFT JOIN (SELECT s.resource_id, SUM(s.quantity) AS qty FROM stock s GROUP BY s.resource_id) st
           ON st.resource_id = res.id
    ORDER BY 4 DESC, res.name;
$$ LANGUAGE sql STABLE;
