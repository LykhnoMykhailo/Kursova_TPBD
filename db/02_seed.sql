-- Довідники, спільні для всіх модулів: демо-користувачі та одиниці виміру.
-- Демо-дані модулів «Будівництво», «Школа», «Ресторан» — у 05_demo_data.sql.
-- Демо-акаунти (лише для локального тестування; пароль = логін + «123»):
--   admin / admin123 (admin), super / super123 (super_admin),
--   deliver / deliver123 (deliver), user / user123 (user)
-- Хеші — werkzeug pbkdf2:sha256. admin має id = 1 (на нього посилаються демо-рухи).
INSERT INTO app_user(username, password_hash, role) VALUES
 ('admin',   'pbkdf2:sha256:1000000$rAZvLarRho8QVdc7$0f7292e744267388e1b79e906fc56523a1e912c260bef5e5526816ead130a29e', 'admin'),
 ('super',   'pbkdf2:sha256:1000000$AjQ5jm5EZiiG9hYL$6d07b487f7dfb78d203d173b330d75445860a5cb1eb54d13b2a8f2c4f59d4957', 'super_admin'),
 ('deliver', 'pbkdf2:sha256:1000000$7cmLPJedrQOtH24p$c7b5bdffd54987e0e62c386ea695c6aea56dfb1916c9c98d3bd1424780bc61da', 'deliver'),
 ('user',    'pbkdf2:sha256:1000000$ztL87HEUZpUvPgtd$ff46eea33390a92004b6326d500500b8fb9a9b0706362156265630fe6702c508', 'user');

-- id одиниць фіксовані: на них посилаються ресурси з 05_demo_data.sql
INSERT INTO unit(id, code, name, kind) VALUES
 (1, 'шт', 'штука', 'count'), (2, 'кг', 'кілограм', 'mass'), (3, 'г', 'грам', 'mass'),
 (4, 'л', 'літр', 'volume'), (5, 'м3', 'кубометр', 'volume'), (6, 'порц', 'порція', 'count'),
 (9, 'м', 'метр погонний', 'length'), (10, 'м2', 'квадратний метр', 'area');
SELECT setval(pg_get_serial_sequence('unit', 'id'), 10);
