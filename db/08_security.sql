-- Ролі та права на рівні PostgreSQL (за темою ЛБ5). Виконується останнім, після створення всіх об'єктів.
-- Паролі беруться зі змінних оточення контейнера (файл .env → docker-compose) командою psql \getenv.
\getenv app_password     APP_DB_PASSWORD
\getenv analyst_password ANALYST_DB_PASSWORD
\getenv monitor_password MONITOR_DB_PASSWORD
SELECT current_database() AS dbname \gset

SET password_encryption = 'scram-sha-256';      -- паролі ролей зберігаються як SCRAM-хеші

-- Підключатися до бази можуть лише явно дозволені ролі
REVOKE CONNECT ON DATABASE :"dbname" FROM PUBLIC;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;

-- 1) Групова роль «лише читання» (без входу) і користувач-аналітик для звітів / pgAdmin
CREATE ROLE readonly NOLOGIN;
GRANT CONNECT ON DATABASE :"dbname" TO readonly;
GRANT USAGE ON SCHEMA public TO readonly;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO readonly;
REVOKE SELECT ON app_user FROM readonly;                       -- хеші паролів не видно
GRANT SELECT (id, username, role, is_active, created_at) ON app_user TO readonly;  -- права на стовпці

CREATE ROLE analyst LOGIN PASSWORD :'analyst_password' IN ROLE readonly;

-- 2) Роль вебзастосунку: лише DML, без DDL (не власник таблиць, не суперкористувач)
CREATE ROLE app_rw LOGIN PASSWORD :'app_password';
GRANT CONNECT ON DATABASE :"dbname" TO app_rw;
GRANT USAGE ON SCHEMA public TO app_rw;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO app_rw;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO app_rw;
-- журнали лише доповнюються: навіть застосунок не може їх змінити чи очистити
REVOKE UPDATE, DELETE, TRUNCATE ON stock_movement, audit_log FROM app_rw;
GRANT UPDATE (supplier_id, user_id, recipe_id) ON stock_movement TO app_rw;  -- для ON DELETE SET NULL
GRANT UPDATE (user_id) ON audit_log TO app_rw;

-- 3) Роль для postgres_exporter (моніторинг, ЛБ4): лише системні метрики
CREATE ROLE monitor LOGIN PASSWORD :'monitor_password';
GRANT CONNECT ON DATABASE :"dbname" TO monitor;
GRANT pg_monitor TO monitor;
