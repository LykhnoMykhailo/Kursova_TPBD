"""Система обліку ресурсів — вебзастосунок (Flask + psycopg 3, чистий SQL)."""
import json
import os
import re
from decimal import Decimal, InvalidOperation
from functools import wraps

import psycopg
from flask import Flask, flash, g, redirect, render_template, request, session, url_for
from psycopg import errors
from psycopg.rows import dict_row
from werkzeug.security import check_password_hash, generate_password_hash

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', 'dev-secret')
DATABASE_URL = os.environ.get('DATABASE_URL', 'postgresql://admin:admin123@localhost:5432/resources')

# ---------- ролі та права ----------
ROLES = {'user': 'Користувач', 'deliver': 'Постачальник', 'admin': 'Адміністратор', 'super_admin': 'Суперадмін'}
# orders       — збирання замовлень (кошик, оформлення)
# stock_in     — надходження на склад
# journal      — перегляд журналу руху
# stock_manage — інші види руху, мінімальні залишки, нові склади
# edit         — розробка рецептів, ресурси, категорії, одиниці (лише в режимі редагування)
# modules      — модулі та їх характеристики
# delete       — видалення записів довідників
# users        — керування користувачами
# reports      — аналітичні звіти та журнал змін (аудит)
PERMS = {
    'user': {'orders'},
    'deliver': {'stock_in', 'journal'},
    'admin': {'orders', 'stock_in', 'journal', 'stock_manage', 'edit', 'reports'},
    'super_admin': {'orders', 'stock_in', 'journal', 'stock_manage', 'edit', 'reports', 'modules', 'delete', 'users'},
}
# Меню: (endpoint, назва, право) або (назва групи, [пункти]) — групи стають випадними списками
NAV = [('index', 'Головна', None),
       ('orders', 'Замовлення', 'orders'),
       ('recipes', 'Рецепти', None),
       ('Склад', [('stock', 'Залишки', None), ('movements', 'Журнал', 'journal')]),
       ('Довідники', [('resources', 'Ресурси', None), ('categories', 'Категорії', None),
                      ('suppliers', 'Постачальники', None), ('units', 'Одиниці виміру', None)]),
       ('Адміністрування', [('reports', 'Звіти', 'reports'), ('domains', 'Модулі', 'modules'),
                            ('users', 'Користувачі', 'users')])]


def visible_nav():
    """Меню з урахуванням прав: порожні групи ховаються."""
    out = []
    for item in NAV:
        if isinstance(item[1], list):
            kids = [(ep, label) for ep, label, p in item[1] if p is None or can(p)]
            if kids:
                out.append((item[0], kids))
        elif item[2] is None or can(item[2]):
            out.append((item[0], item[1]))
    return out
MOVE_TYPES = {'income': 'Надходження', 'consume': 'Витрата', 'produce': 'Виробництво',
              'writeoff': 'Списання', 'adjust': 'Коригування'}
STATUS = {'draft': 'Кошик', 'done': 'Оформлено', 'cancelled': 'Скасовано'}


def can(perm):
    return bool(g.get('user')) and perm in PERMS.get(g.user['role'], set())


def editing():
    """Режим редагування: вмикається вручну, доступний лише тим, хто має право 'edit'."""
    return can('edit') and session.get('edit_mode', False)


def need(perm, edit=False):
    """Декоратор: перевірка права; edit=True — дія доступна лише в режимі редагування."""
    def deco(fn):
        @wraps(fn)
        def wrapper(*a, **kw):
            if not can(perm):
                flash('Недостатньо прав для цієї дії.', 'danger')
                return redirect(request.referrer or url_for('index'))
            if edit and not editing():
                flash('Зміни довідників і рецептів можливі лише в режимі редагування.', 'warning')
                return redirect(request.referrer or url_for('index'))
            return fn(*a, **kw)
        return wrapper
    return deco


# ---------- доступ до БД ----------
def db():
    if 'db' not in g:
        g.db = psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=True)
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    conn = g.pop('db', None)
    if conn is not None:
        conn.close()


def q(sql, params=None):
    return db().execute(sql, params).fetchall()


def q1(sql, params=None):
    return db().execute(sql, params).fetchone()


def err_text(e):
    if isinstance(e, errors.UniqueViolation):
        return 'Такий запис уже існує.'
    if isinstance(e, errors.ForeignKeyViolation):
        return 'Запис використовується в інших таблицях — спершу видаліть пов’язані дані.'
    if isinstance(e, errors.NotNullViolation):
        return 'Не заповнено обов’язкове поле.'
    if isinstance(e, errors.CheckViolation) and getattr(e.diag, 'constraint_name', '') == 'stock_quantity_check':
        return 'Недостатньо ресурсу на складі — списання скасовано повністю.'
    if isinstance(e, errors.CheckViolation):
        return 'Значення не пройшло перевірку (наприклад, від’ємна кількість або складність поза 1–10).'
    return (e.diag.message_primary if getattr(e, 'diag', None) else None) or str(e)


def try_exec(sql, params=None, ok=None):
    """Виконати зміну в транзакції; помилку БД (у т.ч. з тригера) показати користувачу."""
    try:
        with db().transaction():
            db().execute(sql, params)
        if ok:
            flash(ok, 'success')
        return True
    except psycopg.Error as e:
        flash(err_text(e), 'danger')
        return False


def to_num(s, default=None):
    try:
        return Decimal(str(s).replace(',', '.')) if str(s).strip() != '' else default
    except InvalidOperation:
        return default


def to_int(s):
    try:
        return int(s) if s not in (None, '') else None
    except ValueError:
        return None


@app.template_filter('num')
def num(v):
    if v is None:
        return ''
    if isinstance(v, Decimal):
        return format(v.normalize(), 'f')
    return v


@app.template_filter('diffcls')
def diffcls(d):
    """Колір позначки складності здобуття: 1–3 легко, 4–6 середньо, 7–10 важко."""
    d = d or 1
    return 'text-bg-success' if d <= 3 else ('text-bg-warning' if d <= 6 else 'text-bg-danger')


# ---------- вхід ----------
@app.before_request
def load_user():
    g.user = None
    uid = session.get('user_id')
    if uid:
        g.user = q1('SELECT id, username, role FROM app_user WHERE id = %s AND is_active', (uid,))
        if not g.user:
            session.clear()                                   # видалено або заблоковано
        else:
            # тригери аудиту беруть автора змін із цього параметра сеансу
            db().execute("SELECT set_config('app.user_id', %s, false)", (str(g.user['id']),))
    if not g.user and request.endpoint not in ('login', 'static'):
        return redirect(url_for('login', next=request.path))


@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        u = q1('SELECT * FROM app_user WHERE lower(username) = lower(%s)',   # idx_app_user_lower_name
               (request.form.get('username', '').strip(),))
        if u and check_password_hash(u['password_hash'], request.form.get('password', '')) and not u['is_active']:
            flash('Обліковий запис заблоковано. Зверніться до суперадміністратора.', 'danger')
            return render_template('login.html')
        if u and check_password_hash(u['password_hash'], request.form.get('password', '')):
            session.clear()
            session['user_id'] = u['id']
            flash(f'Вітаємо, {u["username"]}! Ваша роль: {ROLES[u["role"]]}.', 'success')
            nxt = request.args.get('next', '')
            return redirect(nxt if nxt.startswith('/') and not nxt.startswith('//') else url_for('index'))
        flash('Невірний логін або пароль.', 'danger')
    return render_template('login.html')


@app.post('/logout')
def logout():
    session.clear()
    return redirect(url_for('login'))


@app.post('/edit-mode')
@need('edit')
def edit_mode():
    session['edit_mode'] = not session.get('edit_mode', False)
    flash('Режим редагування увімкнено.' if session['edit_mode'] else 'Режим редагування вимкнено.', 'info')
    return redirect(request.referrer or url_for('index'))


# ---------- поточний модуль ----------
def cur_domain():
    did = session.get('domain_id')
    if did and q1('SELECT 1 FROM domain WHERE id = %s', (did,)):
        return did
    row = q1('SELECT id FROM domain ORDER BY id LIMIT 1')
    session['domain_id'] = row['id'] if row else None
    return session['domain_id']


@app.context_processor
def inject():
    if not g.get('user'):
        return {'can': can, 'editing': editing}
    return {'nav': visible_nav(),
            'all_domains': q('SELECT id, name FROM domain ORDER BY name'),
            'domain_id': cur_domain(), 'MOVE_TYPES': MOVE_TYPES, 'STATUS': STATUS, 'ROLES': ROLES,
            'can': can, 'editing': editing}


@app.post('/select-domain')
def select():
    session['domain_id'] = to_int(request.form.get('domain_id'))
    return redirect(request.referrer or url_for('index'))


# ---------- головна ----------
@app.get('/')
def index():
    d = cur_domain()
    if not d:
        return redirect(url_for('domains') if can('modules') else url_for('login'))
    stats = q1("""
        SELECT (SELECT count(*) FROM resource WHERE domain_id = %(d)s)                       AS resources,
               (SELECT count(*) FROM recipe r JOIN resource o ON o.id = r.output_resource_id
                 WHERE o.domain_id = %(d)s)                                                   AS recipes,
               (SELECT count(*) FROM recipe r JOIN resource o ON o.id = r.output_resource_id
                 WHERE o.domain_id = %(d)s AND r.is_possible)                                 AS possible,
               (SELECT count(*) FROM warehouse WHERE domain_id = %(d)s)                       AS warehouses,
               (SELECT count(*) FROM production_plan WHERE domain_id = %(d)s AND status='draft') AS carts
    """, {'d': d})
    possible = q("""
        SELECT o.name, max_extra(o.id) AS can
        FROM recipe r JOIN resource o ON o.id = r.output_resource_id
        WHERE o.domain_id = %s AND r.is_possible AND r.is_default ORDER BY o.name""", (d,))
    # поточна складність — з партій, що лишились на складі (v_stock_overview.cur_difficulty)
    low = q("""
        SELECT v.warehouse, v.resource, v.cur_difficulty AS difficulty, v.lots_info, v.quantity, v.min_quantity
        FROM v_stock_overview v
        WHERE v.domain_id = %s AND v.below_min ORDER BY v.cur_difficulty DESC NULLS LAST, v.resource""", (d,))
    moves = q("""
        SELECT m.created_at, m.type, m.quantity, m.comment, r.name AS resource, w.name AS warehouse
        FROM stock_movement m JOIN resource r ON r.id = m.resource_id JOIN warehouse w ON w.id = m.warehouse_id
        WHERE w.domain_id = %s ORDER BY m.id DESC LIMIT 6""", (d,)) if can('journal') else []
    # відкриті кошики: користувач бачить свої, адміністратори — усі (частковий індекс idx_plan_open_carts)
    carts = q(f"""
        SELECT p.id, p.name, u.username,
               (SELECT COALESCE(sum(pi.quantity), 0) FROM plan_item pi WHERE pi.plan_id = p.id) AS total
        FROM production_plan p LEFT JOIN app_user u ON u.id = p.user_id
        WHERE p.domain_id = %s AND p.status = 'draft' {'AND p.user_id = %s' if g.user['role'] == 'user' else ''}
        ORDER BY p.id DESC LIMIT 6""", (d, g.user['id']) if g.user['role'] == 'user' else (d,)) if can('orders') else []
    return render_template('index.html', stats=stats, possible=possible, low=low, moves=moves, carts=carts)


# ---------- користувачі (super_admin) ----------
@app.get('/users')
@need('users')
def users():
    rows = q("""SELECT u.id, u.username, u.role, u.is_active, u.created_at,
                       (SELECT count(*) FROM production_plan p WHERE p.user_id = u.id) AS n_orders,
                       (SELECT count(*) FROM stock_movement m WHERE m.user_id = u.id) AS n_moves
                FROM app_user u ORDER BY u.id""")
    return render_template('users.html', rows=rows)


@app.post('/users/add')
@need('users')
def users_add():
    f = request.form
    if f.get('role') not in ROLES or len(f.get('password', '')) < 6:
        flash('Оберіть роль і вкажіть пароль щонайменше з 6 символів.', 'danger')
    else:
        try_exec('INSERT INTO app_user(username, password_hash, role) VALUES (%s, %s, %s)',
                 (f['username'].strip(), generate_password_hash(f['password'], method='pbkdf2:sha256'), f['role']),
                 'Користувача додано.')
    return redirect(url_for('users'))


@app.post('/users/<int:id>/edit')
@need('users')
def users_edit(id):
    f = request.form
    if id == g.user['id'] and f.get('role') != 'super_admin':
        flash('Не можна знизити роль самому собі.', 'warning')
        return redirect(url_for('users'))
    if f.get('role') in ROLES:
        try_exec('UPDATE app_user SET role = %s WHERE id = %s', (f['role'], id), 'Роль змінено.')
    if f.get('password'):
        if len(f['password']) < 6:
            flash('Пароль має містити щонайменше 6 символів.', 'danger')
        else:
            try_exec('UPDATE app_user SET password_hash = %s WHERE id = %s',
                     (generate_password_hash(f['password'], method='pbkdf2:sha256'), id), 'Пароль змінено.')
    return redirect(url_for('users'))


@app.post('/users/<int:id>/block')
@need('users')
def users_block(id):
    """Блокування / розблокування облікового запису (аналог ALTER USER … NOLOGIN з ЛБ5)."""
    if id == g.user['id']:
        flash('Не можна заблокувати самого себе.', 'warning')
    else:
        try_exec('UPDATE app_user SET is_active = NOT is_active WHERE id = %s', (id,), 'Стан облікового запису змінено.')
    return redirect(url_for('users'))


@app.post('/users/<int:id>/delete')
@need('users')
def users_delete(id):
    if id == g.user['id']:
        flash('Не можна видалити самого себе.', 'warning')
    else:
        try_exec('DELETE FROM app_user WHERE id = %s', (id,), 'Користувача видалено.')
    return redirect(url_for('users'))


# ---------- модулі та характеристики (super_admin) ----------
DATA_TYPES = {'number': 'число', 'text': 'текст', 'bool': 'так / ні'}
CODE_RE = re.compile(r'[a-z][a-z0-9_]{0,29}')


@app.get('/domains')
@need('modules')
def domains():
    rows = q("""SELECT d.*,
                       (SELECT count(*) FROM resource r       WHERE r.domain_id = d.id) AS n_res,
                       (SELECT count(*) FROM recipe rc JOIN resource o ON o.id = rc.output_resource_id
                         WHERE o.domain_id = d.id)                                    AS n_rec,
                       (SELECT count(*) FROM warehouse w      WHERE w.domain_id = d.id) AS n_wh,
                       (SELECT string_agg(a.name, ', ' ORDER BY a.id)
                          FROM attribute_def a WHERE a.domain_id = d.id)              AS fields
                FROM domain d ORDER BY d.name""")
    return render_template('domains.html', rows=rows)


@app.get('/domains/<int:id>')
@need('modules')
def domains_view(id):
    d = q1('SELECT * FROM domain WHERE id = %s', (id,))
    if not d:
        flash('Модуль не знайдено.', 'warning')
        return redirect(url_for('domains'))
    # поля модуля і в скількох ресурсах кожне заповнене (оператор ? для JSONB)
    attrs = q("""SELECT a.*, u.code AS unit,
                        (SELECT count(*) FROM resource r WHERE r.domain_id = a.domain_id AND r.attrs ? a.code) AS used
                 FROM attribute_def a LEFT JOIN unit u ON u.id = a.unit_id
                 WHERE a.domain_id = %s ORDER BY a.id""", (id,))
    sample = q("""SELECT r.name, r.attrs, u.code AS unit FROM resource r JOIN unit u ON u.id = r.unit_id
                  WHERE r.domain_id = %s ORDER BY r.attrs = '{}'::jsonb, r.name LIMIT 5""", (id,))
    n_res = q1('SELECT count(*) AS n FROM resource WHERE domain_id = %s', (id,))['n']
    return render_template('domain_view.html', d=d, attrs=attrs, sample=sample, n_res=n_res,
                           units=q('SELECT id, code, name FROM unit ORDER BY code'), DATA_TYPES=DATA_TYPES)


@app.post('/domains/add')
@need('modules', edit=True)
def domains_add():
    f = request.form
    code = f.get('code', '').strip().lower()
    if not CODE_RE.fullmatch(code):
        flash('Код модуля — латинські малі літери, цифри та «_», починається з літери.', 'danger')
        return redirect(url_for('domains'))
    try:
        with db().transaction():
            row = db().execute('INSERT INTO domain(code, name, description) VALUES (%s, %s, %s) RETURNING id',
                               (code, f['name'].strip(), f.get('description') or None)).fetchone()
        flash('Модуль створено. Додайте поля (характеристики) ресурсів.', 'success')
        return redirect(url_for('domains_view', id=row['id']))
    except psycopg.Error as e:
        flash(err_text(e), 'danger')
        return redirect(url_for('domains'))


@app.post('/domains/<int:id>/edit')
@need('modules', edit=True)
def domains_edit(id):
    f = request.form
    code = f.get('code', '').strip().lower()
    if not CODE_RE.fullmatch(code):
        flash('Код модуля — латинські малі літери, цифри та «_», починається з літери.', 'danger')
    else:
        try_exec('UPDATE domain SET code = %s, name = %s, description = %s WHERE id = %s',
                 (code, f['name'].strip(), f.get('description') or None, id), 'Збережено.')
    return redirect(url_for('domains_view', id=id))


@app.post('/domains/<int:id>/delete')
@need('delete', edit=True)
def domains_delete(id):
    try_exec('DELETE FROM domain WHERE id = %s', (id,), 'Модуль видалено.')
    return redirect(url_for('domains'))


@app.post('/domains/<int:id>/attr')
@need('modules', edit=True)
def domains_attr_add(id):
    f = request.form
    code = f.get('code', '').strip().lower()
    if not CODE_RE.fullmatch(code):
        flash('Код поля — латинські малі літери, цифри та «_», починається з літери (напр. price).', 'danger')
    elif f.get('data_type') not in DATA_TYPES:
        flash('Оберіть тип поля.', 'danger')
    else:
        try_exec('INSERT INTO attribute_def(domain_id, code, name, data_type, unit_id) VALUES (%s,%s,%s,%s,%s)',
                 (id, code, f['name'].strip(), f['data_type'], to_int(f.get('unit_id'))),
                 f'Поле «{f["name"].strip()}» додано.')
    return redirect(url_for('domains_view', id=id) + '#fields')


@app.post('/attr/<int:id>/edit')
@need('modules', edit=True)
def domains_attr_edit(id):
    """Перейменування поля і зміна одиниці (тип і код не змінюються — від них залежать уже внесені значення)."""
    a = q1('SELECT domain_id FROM attribute_def WHERE id = %s', (id,))
    if not a:
        return redirect(url_for('domains'))
    f = request.form
    try_exec('UPDATE attribute_def SET name = %s, unit_id = %s WHERE id = %s',
             (f['name'].strip(), to_int(f.get('unit_id')), id), 'Поле збережено.')
    return redirect(url_for('domains_view', id=a['domain_id']) + '#fields')


@app.post('/attr/<int:id>/delete')
@need('delete', edit=True)
def domains_attr_delete(id):
    a = q1('SELECT domain_id, code, name FROM attribute_def WHERE id = %s', (id,))
    if not a:
        return redirect(url_for('domains'))
    try:
        with db().transaction():   # разом з описом поля прибираємо і його значення з ресурсів модуля
            db().execute('UPDATE resource SET attrs = attrs - %s WHERE domain_id = %s AND attrs ? %s',
                         (a['code'], a['domain_id'], a['code']))
            db().execute('DELETE FROM attribute_def WHERE id = %s', (id,))
        flash(f'Поле «{a["name"]}» і його значення в ресурсах видалено.', 'success')
    except psycopg.Error as e:
        flash(err_text(e), 'danger')
    return redirect(url_for('domains_view', id=a['domain_id']) + '#fields')


# ---------- одиниці виміру ----------
@app.get('/units')
def units():
    return render_template('units.html', rows=q("""
        SELECT u.*, (SELECT count(*) FROM resource r WHERE r.unit_id = u.id) AS used
        FROM unit u ORDER BY u.kind, u.code"""))


@app.post('/units/add')
@need('edit', edit=True)
def units_add():
    f = request.form
    try_exec('INSERT INTO unit(code, name, kind) VALUES (%s, %s, %s)',
             (f['code'].strip(), f['name'].strip(), f['kind']), 'Одиницю додано.')
    return redirect(url_for('units'))


@app.post('/units/<int:id>/delete')
@need('delete', edit=True)
def units_delete(id):
    try_exec('DELETE FROM unit WHERE id = %s', (id,), 'Одиницю видалено.')
    return redirect(url_for('units'))


# ---------- категорії ----------
@app.get('/categories')
def categories():
    d = cur_domain()
    rows = q("""SELECT c.*, p.name AS parent, (SELECT count(*) FROM resource r WHERE r.category_id = c.id) AS n
                FROM category c LEFT JOIN category p ON p.id = c.parent_id
                WHERE c.domain_id = %s ORDER BY c.name""", (d,))
    return render_template('categories.html', rows=rows)


@app.post('/categories/add')
@need('edit', edit=True)
def categories_add():
    f = request.form
    try_exec('INSERT INTO category(domain_id, name, parent_id) VALUES (%s, %s, %s)',
             (cur_domain(), f['name'].strip(), to_int(f.get('parent_id'))), 'Категорію додано.')
    return redirect(url_for('categories'))


@app.post('/categories/<int:id>/edit')
@need('edit', edit=True)
def categories_edit(id):
    f = request.form
    parent = to_int(f.get('parent_id'))
    if parent == id:
        flash('Категорія не може бути батьківською сама собі.', 'danger')
    else:
        try_exec('UPDATE category SET name = %s, parent_id = %s WHERE id = %s',
                 (f['name'].strip(), parent, id), 'Збережено.')
    return redirect(url_for('categories'))


@app.post('/categories/<int:id>/delete')
@need('delete', edit=True)
def categories_delete(id):
    try_exec('DELETE FROM category WHERE id = %s', (id,), 'Категорію видалено.')
    return redirect(url_for('categories'))


# ---------- постачальники ----------
@app.get('/suppliers')
def suppliers():
    d = cur_domain()
    if not d:
        return redirect(url_for('index'))
    rows = q("""SELECT s.*,
                       (SELECT count(*) FROM stock_movement m WHERE m.supplier_id = s.id) AS n_deliveries
                FROM supplier s WHERE s.domain_id = %s ORDER BY s.name""", (d,))
    offers = q("""SELECT rs.*, r.name AS resource, u.code AS unit
                  FROM resource_supplier rs JOIN resource r ON r.id = rs.resource_id
                  JOIN unit u ON u.id = r.unit_id JOIN supplier s ON s.id = rs.supplier_id
                  WHERE s.domain_id = %s ORDER BY r.name""", (d,))
    by_sup = {s['id']: [o for o in offers if o['supplier_id'] == s['id']] for s in rows}
    res = q('SELECT id, name FROM resource WHERE domain_id = %s ORDER BY name', (d,))
    return render_template('suppliers.html', rows=rows, by_sup=by_sup, res=res)


@app.post('/suppliers/add')
@need('edit', edit=True)
def suppliers_add():
    f = request.form
    try_exec('INSERT INTO supplier(domain_id, name, contact, address, notes) VALUES (%s, %s, %s, %s, %s)',
             (cur_domain(), f['name'].strip(), f.get('contact') or None, f.get('address') or None,
              f.get('notes') or None), 'Постачальника додано.')
    return redirect(url_for('suppliers'))


@app.post('/suppliers/<int:id>/edit')
@need('edit', edit=True)
def suppliers_edit(id):
    f = request.form
    try_exec('UPDATE supplier SET name = %s, contact = %s, address = %s, notes = %s WHERE id = %s',
             (f['name'].strip(), f.get('contact') or None, f.get('address') or None, f.get('notes') or None, id),
             'Збережено.')
    return redirect(url_for('suppliers'))


@app.post('/suppliers/<int:id>/delete')
@need('delete', edit=True)
def suppliers_delete(id):
    try_exec('DELETE FROM supplier WHERE id = %s', (id,), 'Постачальника видалено.')
    return redirect(url_for('suppliers'))


@app.post('/suppliers/<int:id>/offer')
@need('edit', edit=True)
def suppliers_offer_add(id):
    f = request.form
    diff = to_int(f.get('difficulty'))
    if not diff or not 1 <= diff <= 10:
        flash('Складність має бути від 1 до 10.', 'danger')
    else:
        # складність пропозиції переходить у партію при кожній поставці від цієї компанії
        try_exec("""INSERT INTO resource_supplier(resource_id, supplier_id, difficulty, price) VALUES (%s, %s, %s, %s)
                    ON CONFLICT (resource_id, supplier_id)
                    DO UPDATE SET difficulty = EXCLUDED.difficulty, price = EXCLUDED.price""",
                 (to_int(f.get('resource_id')), id, diff, to_num(f.get('price'))),
                 'Пропозицію збережено. Нові поставки від цієї компанії отримають цю складність.')
    return redirect(url_for('suppliers') + f'#s{id}')


@app.post('/suppliers/<int:id>/offer/<int:res>/delete')
@need('edit', edit=True)
def suppliers_offer_delete(id, res):
    try_exec('DELETE FROM resource_supplier WHERE supplier_id = %s AND resource_id = %s', (id, res),
             'Пропозицію прибрано.')
    return redirect(url_for('suppliers') + f'#s{id}')


# ---------- ресурси ----------
RES_SORT = {'name': 'r.name', 'category': 'c.name NULLS LAST, r.name',
            'stock': 'stock DESC, r.name', 'type': 'has_recipe DESC, r.name',
            'difficulty': 'r.difficulty DESC NULLS LAST, r.name'}


@app.get('/resources')
def resources():
    d = cur_domain()
    if not d:
        return redirect(url_for('index'))
    where, params = ['r.domain_id = %s'], [d]
    s = request.args.get('q', '').strip()
    if s:
        where.append('r.name ILIKE %s')
        params.append(f'%{s}%')
    cat = to_int(request.args.get('cat'))
    if cat:
        where.append('r.category_id = %s')
        params.append(cat)
    dmin = to_int(request.args.get('dmin'))
    if dmin:
        where.append('r.difficulty >= %s')
        params.append(dmin)
    sort = request.args.get('sort', 'name')
    rows = q(f"""
        SELECT r.id, r.name, r.attrs, r.difficulty, c.name AS category, u.code AS unit,
               COALESCE(st.quantity, 0) AS stock,
               EXISTS (SELECT 1 FROM recipe x WHERE x.output_resource_id = r.id) AS has_recipe,
               (SELECT count(*) FROM resource_supplier rs WHERE rs.resource_id = r.id) AS n_sup
        FROM resource r
        LEFT JOIN category c     ON c.id = r.category_id
        JOIN unit u              ON u.id = r.unit_id
        LEFT JOIN stock_total st ON st.resource_id = r.id
        WHERE {' AND '.join(where)}
        ORDER BY {RES_SORT.get(sort, 'r.name')}""", params)
    attr_defs = q('SELECT code, name FROM attribute_def WHERE domain_id = %s ORDER BY id', (d,))
    cats = q('SELECT id, name FROM category WHERE domain_id = %s ORDER BY name', (d,))
    return render_template('resources.html', rows=rows, attr_defs=attr_defs, cats=cats,
                           s=s, cat=cat, sort=sort, dmin=dmin)


def resource_form_data(d):
    return {'cats': q('SELECT id, name FROM category WHERE domain_id = %s ORDER BY name', (d,)),
            'units': q('SELECT id, code, name FROM unit ORDER BY code'),
            'attr_defs': q('SELECT * FROM attribute_def WHERE domain_id = %s ORDER BY id', (d,))}


def read_attrs(attr_defs, form):
    attrs = {}
    for a in attr_defs:
        v = form.get('attr_' + a['code'], '').strip()
        if a['data_type'] == 'bool':
            attrs[a['code']] = v == 'on'
        elif v == '':
            continue
        elif a['data_type'] == 'number':
            n = to_num(v)
            if n is not None:
                attrs[a['code']] = float(n)
        else:
            attrs[a['code']] = v
    return json.dumps(attrs, ensure_ascii=False)


@app.route('/resources/new', methods=['GET', 'POST'])
@need('edit', edit=True)
def resources_new():
    d = cur_domain()
    data = resource_form_data(d)
    if request.method == 'POST':
        f = request.form
        # складність не вводиться: її дасть перша пропозиція компанії (тригер trg_resource_difficulty)
        if try_exec("""INSERT INTO resource(domain_id, category_id, unit_id, name, description, attrs)
                       VALUES (%s, %s, %s, %s, %s, %s)""",
                    (d, to_int(f.get('category_id')), to_int(f.get('unit_id')), f['name'].strip(),
                     f.get('description') or None, read_attrs(data['attr_defs'], f)), 'Ресурс додано.'):
            return redirect(url_for('resources'))
    return render_template('resource_form.html', r=None, sups=[], **data)


@app.route('/resources/<int:id>/edit', methods=['GET', 'POST'])
@need('edit', edit=True)
def resources_edit(id):
    r = q1('SELECT * FROM resource WHERE id = %s', (id,))
    if not r:
        flash('Ресурс не знайдено.', 'warning')
        return redirect(url_for('resources'))
    data = resource_form_data(r['domain_id'])
    sups = q("""SELECT s.id, s.name, s.address, rs.difficulty, rs.price
                FROM resource_supplier rs JOIN supplier s ON s.id = rs.supplier_id
                WHERE rs.resource_id = %s ORDER BY rs.difficulty, rs.price NULLS LAST""", (id,))
    if request.method == 'POST':
        f = request.form
        # складність тут не змінюється — лише через пропозиції компаній (сторінка «Постачальники»)
        if try_exec("""UPDATE resource SET category_id = %s, unit_id = %s, name = %s, description = %s,
                       attrs = %s WHERE id = %s""",
                    (to_int(f.get('category_id')), to_int(f.get('unit_id')), f['name'].strip(),
                     f.get('description') or None, read_attrs(data['attr_defs'], f), id), 'Збережено.'):
            return redirect(url_for('resources'))
    return render_template('resource_form.html', r=r, sups=sups, **data)


@app.post('/resources/<int:id>/delete')
@need('delete', edit=True)
def resources_delete(id):
    try_exec('DELETE FROM resource WHERE id = %s', (id,), 'Ресурс видалено.')
    return redirect(url_for('resources'))


# ---------- рецепти ----------
@app.get('/recipes')
def recipes():
    d = cur_domain()
    if not d:
        return redirect(url_for('index'))
    only = request.args.get('only')
    rows = q(f"""
        SELECT rc.id, o.name AS output, rc.output_qty, u.code AS unit, rc.is_possible, rc.is_default,
               s.name AS station, rc.duration_min,
               (SELECT string_agg(i.name || ' × ' || trim_scale(c.quantity), ', ' ORDER BY i.name)
                  FROM recipe_component c JOIN resource i ON i.id = c.resource_id
                 WHERE c.recipe_id = rc.id) AS comps,
               (SELECT max(i.difficulty) FROM recipe_component c JOIN resource i ON i.id = c.resource_id
                 WHERE c.recipe_id = rc.id) AS max_difficulty
        FROM recipe rc
        JOIN resource o     ON o.id = rc.output_resource_id
        JOIN unit u         ON u.id = o.unit_id
        LEFT JOIN station s ON s.id = rc.station_id
        WHERE o.domain_id = %s {'AND rc.is_possible' if only == 'possible' else ''}
        ORDER BY o.name""", (d,))
    return render_template('recipes.html', rows=rows, only=only)


def recipe_form_data(d):
    return {'resources': q('SELECT id, name FROM resource WHERE domain_id = %s ORDER BY name', (d,)),
            'stations': q('SELECT id, name FROM station WHERE domain_id = %s ORDER BY name', (d,))}


@app.route('/recipes/new', methods=['GET', 'POST'])
@need('edit', edit=True)
def recipes_new():
    d = cur_domain()
    if request.method == 'POST':
        f = request.form
        try:
            with db().transaction():
                row = db().execute("""
                    INSERT INTO recipe(output_resource_id, output_qty, station_id, duration_min, is_default, notes)
                    VALUES (%s, %s, %s, %s, %s, %s) RETURNING id""",
                    (to_int(f.get('output_resource_id')), to_num(f.get('output_qty'), 1),
                     to_int(f.get('station_id')), to_num(f.get('duration_min')),
                     'is_default' in f, f.get('notes') or None)).fetchone()
            flash('Рецепт створено — додайте складники.', 'success')
            return redirect(url_for('recipes_edit', id=row['id']))
        except psycopg.Error as e:
            flash(err_text(e) if not isinstance(e, errors.UniqueViolation)
                  else 'Для цього ресурсу вже є рецепт за замовчуванням.', 'danger')
    return render_template('recipe_new.html', **recipe_form_data(d))


@app.get('/recipes/<int:id>')
def recipes_edit(id):
    r = q1("""SELECT rc.*, o.name AS output, o.domain_id, u.code AS unit
              FROM recipe rc JOIN resource o ON o.id = rc.output_resource_id JOIN unit u ON u.id = o.unit_id
              WHERE rc.id = %s""", (id,))
    if not r:
        flash('Рецепт не знайдено.', 'warning')
        return redirect(url_for('recipes'))
    comps = q("""SELECT c.resource_id, c.quantity, i.name, i.difficulty, u.code AS unit,
                        COALESCE(st.quantity, 0) AS stock,
                        EXISTS (SELECT 1 FROM recipe x WHERE x.output_resource_id = i.id AND x.is_default) AS nested
                 FROM recipe_component c JOIN resource i ON i.id = c.resource_id JOIN unit u ON u.id = i.unit_id
                 LEFT JOIN stock_total st ON st.resource_id = i.id
                 WHERE c.recipe_id = %s ORDER BY i.name""", (id,))
    # Що піде на 1 виріб з урахуванням складу (розкриття до сировини)
    alloc = q("""SELECT i.name, i.difficulty, u.code AS unit, a.used_qty, a.shortage_qty
                 FROM allocate(jsonb_build_object(%s::int, 1)) a
                 JOIN resource i ON i.id = a.res_id JOIN unit u ON u.id = i.unit_id
                 ORDER BY a.shortage_qty DESC, i.name""", (r['output_resource_id'],)) if r['is_default'] else []
    can_make = q1('SELECT max_extra(%s) AS n', (r['output_resource_id'],))['n'] if r['is_default'] else None
    return render_template('recipe_edit.html', r=r, comps=comps, alloc=alloc, can_make=can_make,
                           **recipe_form_data(r['domain_id']))


@app.post('/recipes/<int:id>/update')
@need('edit', edit=True)
def recipes_update(id):
    f = request.form
    try_exec("""UPDATE recipe SET output_qty = %s, station_id = %s, duration_min = %s, is_default = %s, notes = %s
                WHERE id = %s""",
             (to_num(f.get('output_qty'), 1), to_int(f.get('station_id')), to_num(f.get('duration_min')),
              'is_default' in f, f.get('notes') or None, id), 'Рецепт збережено.')
    return redirect(url_for('recipes_edit', id=id))


@app.post('/recipes/<int:id>/delete')
@need('delete', edit=True)
def recipes_delete(id):
    try_exec('DELETE FROM recipe WHERE id = %s', (id,), 'Рецепт видалено.')
    return redirect(url_for('recipes'))


@app.post('/recipes/<int:id>/comp')
@need('edit', edit=True)
def recipes_comp_add(id):
    f = request.form
    qty = to_num(f.get('quantity'))
    if not qty or qty <= 0:
        flash('Кількість має бути більшою за 0.', 'danger')
    else:
        # тригер trg_recipe_cycle не дасть створити цикл
        try_exec("""INSERT INTO recipe_component(recipe_id, resource_id, quantity) VALUES (%s, %s, %s)
                    ON CONFLICT (recipe_id, resource_id) DO UPDATE SET quantity = EXCLUDED.quantity""",
                 (id, to_int(f.get('resource_id')), qty), 'Складник збережено.')
    return redirect(url_for('recipes_edit', id=id))


@app.post('/recipes/<int:id>/comp/<int:res>/delete')
@need('edit', edit=True)
def recipes_comp_del(id, res):
    try_exec('DELETE FROM recipe_component WHERE recipe_id = %s AND resource_id = %s', (id, res),
             'Складник прибрано.')
    return redirect(url_for('recipes_edit', id=id))


# ---------- склади та залишки ----------
@app.get('/stock')
def stock():
    d = cur_domain()
    if not d:
        return redirect(url_for('index'))
    whs = q('SELECT * FROM warehouse WHERE domain_id = %s ORDER BY name', (d,))
    # представлення v_stock_overview (JOIN залишків, складів, ресурсів, одиниць)
    items = q("""SELECT v.*, v.resource AS name FROM v_stock_overview v
                 WHERE v.domain_id = %s ORDER BY v.resource""", (d,))
    by_wh = {w['id']: [i for i in items if i['warehouse_id'] == w['id']] for w in whs}
    # залишок кожного ресурсу в розрізі компаній-постачальників (партії, згруповані за компанією і складністю)
    lots = q("""SELECT l.warehouse_id, l.resource_id, COALESCE(s.name, 'невідомо') AS company,
                       l.difficulty, SUM(l.quantity_left) AS qty
                FROM stock_lot l
                JOIN warehouse w      ON w.id = l.warehouse_id
                LEFT JOIN supplier s  ON s.id = l.supplier_id
                WHERE w.domain_id = %s AND l.quantity_left > 0
                GROUP BY l.warehouse_id, l.resource_id, COALESCE(s.name, 'невідомо'), l.difficulty
                ORDER BY l.difficulty NULLS LAST, company""", (d,))
    by_lot = {}
    for lt in lots:
        by_lot.setdefault((lt['warehouse_id'], lt['resource_id']), []).append(lt)
    res = q('SELECT id, name, difficulty FROM resource WHERE domain_id = %s ORDER BY name', (d,))
    types = {k: v for k, v in MOVE_TYPES.items()
             if k == 'income' or (can('stock_manage') and k != 'produce')}
    # постачальники з переліком ресурсів, які вони везуть (для фільтра у формі надходження)
    sups = q("""SELECT s.id, s.name,
                       COALESCE(string_agg(rs.resource_id::text, ' '), '') AS res_ids
                FROM supplier s LEFT JOIN resource_supplier rs ON rs.supplier_id = s.id
                WHERE s.domain_id = %s GROUP BY s.id, s.name ORDER BY s.name""", (d,))
    return render_template('stock.html', whs=whs, by_wh=by_wh, by_lot=by_lot, res=res, types=types, sups=sups)


@app.post('/stock/warehouse')
@need('stock_manage')
def stock_wh_add():
    f = request.form
    try_exec('INSERT INTO warehouse(domain_id, name, address) VALUES (%s, %s, %s)',
             (cur_domain(), f['name'].strip(), f.get('address') or None), 'Склад додано.')
    return redirect(url_for('stock'))


@app.post('/stock/warehouse/<int:id>/delete')
@need('delete')
def stock_wh_delete(id):
    try_exec('DELETE FROM warehouse WHERE id = %s', (id,), 'Склад видалено.')
    return redirect(url_for('stock'))


@app.post('/stock/move')
@need('stock_in')
def stock_move():
    """Єдина форма руху: один або кілька рядків «ресурс — кількість».
    Надходження — процедура receive_delivery (помилкова позиція відхиляється окремо, решта приймається).
    Інші види руху — усі рядки в одній транзакції: або всі, або жоден."""
    f = request.form
    kind, wh = f.get('type', 'income'), to_int(f.get('warehouse_id'))
    comment = (f.get('comment') or '').strip() or None
    if kind not in MOVE_TYPES or kind == 'produce':
        flash('Оберіть вид руху.', 'danger')
        return redirect(url_for('stock'))
    if kind != 'income' and not can('stock_manage'):
        flash('Ваша роль дозволяє лише надходження на склад.', 'danger')
        return redirect(url_for('stock'))
    rows = [(to_int(r), to_num(qv)) for r, qv in zip(f.getlist('resource_id'), f.getlist('quantity'))
            if r and (qv or '').strip()]
    if not rows:
        flash('Додайте хоча б один рядок: ресурс і кількість.', 'warning')
        return redirect(url_for('stock'))
    if kind == 'income' and not to_int(f.get('supplier_id')):
        flash('Оберіть компанію-постачальника: складність партії береться з її пропозиції.', 'warning')
        return redirect(url_for('stock'))
    try:
        if kind == 'income':
            items = [{'resource_id': r, 'quantity': str(qv) if qv is not None else None} for r, qv in rows]
            with db().transaction():
                res = db().execute('CALL receive_delivery(%s, %s, %s, %s::jsonb, %s, NULL, NULL)',
                                   (wh, to_int(f.get('supplier_id')), g.user['id'], json.dumps(items),
                                    comment)).fetchone()
            ok = res['p_accepted'] == len(rows)
            flash(f'Прийнято позицій: {res["p_accepted"]} з {len(rows)}.', 'success' if ok else 'warning')
            if res['p_rejected']:
                flash('Відхилено: ' + res['p_rejected'], 'danger')
        else:
            if any(qv is None or qv == 0 for _, qv in rows):
                flash('Кількість у кожному рядку має бути ненульовою.', 'danger')
                return redirect(url_for('stock'))
            sign = -1 if kind in ('consume', 'writeoff') else 1
            # тригери: trg_movement_role (права), apply_movement (залишок), trg_stock_flags (прапорці рецептів)
            with db().transaction():
                for r, qv in rows:
                    db().execute("""INSERT INTO stock_movement(warehouse_id, resource_id, user_id, type, quantity, comment)
                                    VALUES (%s, %s, %s, %s, %s, %s)""",
                                 (wh, r, g.user['id'], kind, sign * abs(qv) if kind != 'adjust' else qv, comment))
            flash(f'{MOVE_TYPES[kind]}: записано позицій — {len(rows)}.', 'success')
    except psycopg.Error as e:
        flash(err_text(e), 'danger')
    return redirect(url_for('stock'))


@app.post('/stock/min')
@need('stock_manage')
def stock_min():
    f = request.form
    # оновлення через представлення: тригер INSTEAD OF дозволяє змінити лише мінімум
    try_exec('UPDATE v_stock_overview SET min_quantity = %s WHERE warehouse_id = %s AND resource_id = %s',
             (to_num(f.get('min_quantity'), 0), to_int(f.get('warehouse_id')), to_int(f.get('resource_id'))),
             'Мінімальний залишок збережено.')
    return redirect(url_for('stock'))


AUDIT_SQL = """SELECT a.changed_at, COALESCE(u.username, 'система') AS username, a.action,
       a.table_name, a.row_key,
       COALESCE(a.new_data ->> 'name', a.old_data ->> 'name', a.new_data ->> 'username',
                a.old_data ->> 'username', a.new_data ->> 'error', '') AS what
FROM audit_log a
LEFT JOIN app_user u ON u.id = a.user_id
ORDER BY a.id DESC
LIMIT 200"""
AUDIT_TABLES = {'recipe': 'Рецепт', 'recipe_component': 'Складник рецепта', 'resource': 'Ресурс',
                'resource_supplier': 'Пропозиція постачальника', 'supplier': 'Постачальник',
                'category': 'Категорія', 'domain': 'Модуль', 'app_user': 'Користувач',
                'production_plan': 'Замовлення'}
AUDIT_ACTIONS = {'INSERT': 'додано', 'UPDATE': 'змінено', 'DELETE': 'видалено', 'FAIL': 'невдала спроба'}


@app.get('/movements')
@need('journal')
def movements():
    d = cur_domain()
    tab = request.args.get('tab', 'moves')
    if tab == 'audit' and can('reports'):
        return render_template('movements.html', tab='audit', rows=q(AUDIT_SQL), kind=None,
                               AUDIT_TABLES=AUDIT_TABLES, AUDIT_ACTIONS=AUDIT_ACTIONS)
    kind = request.args.get('type')
    rows = q(f"""
        SELECT m.*, r.name AS resource, u.code AS unit, w.name AS warehouse, au.username, s.name AS supplier
        FROM stock_movement m
        JOIN resource r  ON r.id = m.resource_id JOIN unit u ON u.id = r.unit_id
        JOIN warehouse w ON w.id = m.warehouse_id
        LEFT JOIN app_user au ON au.id = m.user_id
        LEFT JOIN supplier s  ON s.id = m.supplier_id
        WHERE w.domain_id = %s {'AND m.type = %s' if kind in MOVE_TYPES else ''}
        ORDER BY m.id DESC LIMIT 300""", (d, kind) if kind in MOVE_TYPES else (d,))
    return render_template('movements.html', tab='moves', rows=rows, kind=kind)


# ---------- звіти: інформаційно-пошукові запити (ПР4) ----------
# Кожен звіт — окремий SQL-запит певного типу; %(d)s — поточний модуль.
REPORTS = [
    {'key': 'consumption', 'title': 'Витрата матеріалів за замовленнями',
     'kind': 'INNER JOIN 4 таблиць + GROUP BY / HAVING + агрегати',
     'sql': """SELECT r.name AS "Ресурс", u.code AS "Од.",
       COUNT(DISTINCT m.comment) AS "Замовлень",
       -SUM(m.quantity) AS "Витрачено",
       ROUND(AVG(-m.quantity), 2) AS "Сер. на замовлення"
FROM stock_movement m
JOIN resource r  ON r.id = m.resource_id
JOIN unit u      ON u.id = r.unit_id
JOIN warehouse w ON w.id = m.warehouse_id
WHERE w.domain_id = %(d)s AND m.type = 'consume'
GROUP BY r.name, u.code
HAVING SUM(m.quantity) < 0
ORDER BY 4 DESC"""},
    {'key': 'no_suppliers', 'title': 'Сировина без жодного постачальника',
     'kind': 'LEFT JOIN … IS NULL + NOT EXISTS',
     'sql': """SELECT r.name AS "Ресурс", c.name AS "Категорія", r.difficulty AS "Складність"
FROM resource r
LEFT JOIN resource_supplier rs ON rs.resource_id = r.id
LEFT JOIN category c           ON c.id = r.category_id
WHERE r.domain_id = %(d)s
  AND rs.resource_id IS NULL
  AND NOT EXISTS (SELECT 1 FROM recipe x WHERE x.output_resource_id = r.id)
ORDER BY r.difficulty DESC NULLS LAST, r.name"""},
    {'key': 'supplier_matrix', 'title': 'Постачальники × сировина (повний огляд)',
     'kind': 'FULL OUTER JOIN + CTE',
     'sql': """WITH s AS (SELECT * FROM supplier WHERE domain_id = %(d)s),
     raw AS (SELECT * FROM resource res WHERE res.domain_id = %(d)s
             AND NOT EXISTS (SELECT 1 FROM recipe x WHERE x.output_resource_id = res.id)),
     link AS (SELECT rs.* FROM resource_supplier rs JOIN s ON s.id = rs.supplier_id)
SELECT COALESCE(s.name, '— немає постачальника —') AS "Постачальник",
       COALESCE(raw.name, '— нічого не постачає —') AS "Ресурс",
       link.difficulty AS "Складність", link.price AS "Ціна"
FROM s
FULL OUTER JOIN link ON link.supplier_id = s.id
FULL OUTER JOIN raw  ON raw.id = link.resource_id
ORDER BY 1, 2"""},
    {'key': 'ready_recipes', 'title': 'Рецепти, усі прямі складники яких є на складі',
     'kind': 'Корельований підзапит NOT EXISTS + виклик функції',
     'sql': """SELECT o.name AS "Рецепт", COUNT(rc.resource_id) AS "Складників",
       max_extra(o.id) AS "Можна зробити"
FROM recipe rp
JOIN resource o          ON o.id = rp.output_resource_id
JOIN recipe_component rc ON rc.recipe_id = rp.id
WHERE o.domain_id = %(d)s AND rp.is_default
  AND NOT EXISTS (
      SELECT 1 FROM recipe_component c2
      LEFT JOIN stock_total st ON st.resource_id = c2.resource_id
      WHERE c2.recipe_id = rp.id AND COALESCE(st.quantity, 0) < c2.quantity)
GROUP BY o.id, o.name
ORDER BY 3 DESC"""},
    {'key': 'above_avg_price', 'title': 'Пропозиції, дорожчі за середню ціну ресурсу',
     'kind': 'Скалярний корельований підзапит з AVG',
     'sql': """SELECT r.name AS "Ресурс", s.name AS "Постачальник", rs.price AS "Ціна",
       ROUND((SELECT AVG(x.price) FROM resource_supplier x
              WHERE x.resource_id = rs.resource_id), 2) AS "Середня ціна",
       rs.difficulty AS "Складність"
FROM resource_supplier rs
JOIN resource r ON r.id = rs.resource_id
JOIN supplier s ON s.id = rs.supplier_id
WHERE r.domain_id = %(d)s
  AND rs.price > (SELECT AVG(x.price) FROM resource_supplier x
                  WHERE x.resource_id = rs.resource_id)
ORDER BY r.name, rs.price DESC"""},
    {'key': 'user_activity', 'title': 'Активність користувачів у модулі',
     'kind': 'RIGHT JOIN + COUNT … FILTER + підзапит у SELECT',
     'sql': """SELECT u.username AS "Користувач", u.role AS "Роль",
       COUNT(DISTINCT p.id) AS "Замовлень",
       COUNT(DISTINCT p.id) FILTER (WHERE p.status = 'done') AS "Оформлено",
       (SELECT COUNT(*) FROM stock_movement m
         JOIN warehouse w ON w.id = m.warehouse_id
        WHERE m.user_id = u.id AND w.domain_id = %(d)s) AS "Рухів на складі"
FROM production_plan p
RIGHT JOIN app_user u ON u.id = p.user_id AND p.domain_id = %(d)s
GROUP BY u.id, u.username, u.role
ORDER BY 3 DESC, 1"""},
]


@app.get('/reports')
@need('reports')
def reports():
    key = request.args.get('r', REPORTS[0]['key'])
    rep = next((r for r in REPORTS if r['key'] == key), REPORTS[0])
    cur = db().execute(rep['sql'], {'d': cur_domain()})
    cols = [c.name for c in cur.description]
    return render_template('reports.html', reports=REPORTS, rep=rep, cols=cols, rows=cur.fetchall())


# ---------- замовлення (кошик, максимум, оформлення) ----------
def own_only():
    """Роль user бачить лише власні замовлення; адміністратори — усі."""
    return g.user['role'] == 'user'


def get_order(id):
    p = q1("""SELECT p.*, u.username FROM production_plan p LEFT JOIN app_user u ON u.id = p.user_id
              WHERE p.id = %s""", (id,))
    if p and own_only() and p['user_id'] != g.user['id']:
        return None
    return p


@app.get('/orders')
@need('orders')
def orders():
    d = cur_domain()
    if not d:
        return redirect(url_for('index'))
    rows = q(f"""SELECT p.*, u.username,
                       (SELECT count(*) FROM plan_item pi WHERE pi.plan_id = p.id) AS n_items,
                       (SELECT COALESCE(sum(pi.quantity), 0) FROM plan_item pi WHERE pi.plan_id = p.id) AS total
                FROM production_plan p LEFT JOIN app_user u ON u.id = p.user_id
                WHERE p.domain_id = %s {'AND p.user_id = %s' if own_only() else ''}
                ORDER BY (p.status = 'draft') DESC, p.id DESC""",
             (d, g.user['id']) if own_only() else (d,))
    return render_template('orders.html', rows=rows)


@app.post('/orders/new')
@need('orders')
def orders_new():
    name = request.form.get('name', '').strip() or 'Нове замовлення'
    try:
        row = db().execute("""INSERT INTO production_plan(domain_id, user_id, name) VALUES (%s, %s, %s)
                              RETURNING id""", (cur_domain(), g.user['id'], name)).fetchone()
        return redirect(url_for('orders_view', id=row['id']))
    except psycopg.Error as e:
        flash(err_text(e), 'danger')
        return redirect(url_for('orders'))


@app.get('/orders/<int:id>')
@need('orders')
def orders_view(id):
    p = get_order(id)
    if not p:
        flash('Замовлення не знайдено.', 'warning')
        return redirect(url_for('orders'))
    if p['domain_id'] != session.get('domain_id'):
        session['domain_id'] = p['domain_id']
    options, alloc, moves = [], [], []
    if p['status'] == 'draft':
        # Режим «максимум»: скільки ще можна додати кожного рецепта з урахуванням кошика
        options = q('SELECT * FROM craft_options(%s)', (id,))
        # для нестачі підказуємо найлегше джерело (мінімальна складність, потім ціна)
        # pl — з яких партій (компаній) візьметься потрібна кількість: lot_plan() бере найлегші по всіх складах;
        # plan_difficulty — складність саме цих екземплярів. src — найлегше джерело для докупівлі при нестачі.
        alloc = q("""SELECT i.name, pl.plan_difficulty AS difficulty, pl.plan_info, u.code AS unit,
                            a.used_qty, a.shortage_qty,
                            COALESCE(st.quantity, 0) AS stock, src.name AS source, src.price AS source_price
                     FROM allocate(order_items(%s)) a
                     JOIN resource i ON i.id = a.res_id JOIN unit u ON u.id = i.unit_id
                     LEFT JOIN stock_total st ON st.resource_id = i.id
                     LEFT JOIN LATERAL (
                         SELECT MAX(g.d) AS plan_difficulty,
                                string_agg(g.company || ' — ' || trim_scale(g.qty) || ' (складн. '
                                           || COALESCE(g.d::text, '—') || ')', '; ' ORDER BY g.d NULLS LAST) AS plan_info
                         FROM (SELECT COALESCE(s.name, 'невідомо') AS company, p.lot_difficulty AS d, SUM(p.take) AS qty
                               FROM lot_plan(i.id, a.used_qty) p LEFT JOIN supplier s ON s.id = p.sup_id
                               GROUP BY 1, 2) g
                     ) pl ON TRUE
                     LEFT JOIN LATERAL (
                         SELECT s.name, rs.price FROM resource_supplier rs JOIN supplier s ON s.id = rs.supplier_id
                         WHERE rs.resource_id = i.id ORDER BY rs.difficulty, rs.price NULLS LAST LIMIT 1
                     ) src ON TRUE
                     ORDER BY a.shortage_qty DESC, i.name""", (id,))
    else:
        moves = q("""SELECT m.*, r.name AS resource, u.code AS unit, w.name AS warehouse
                     FROM stock_movement m JOIN resource r ON r.id = m.resource_id
                     JOIN unit u ON u.id = r.unit_id JOIN warehouse w ON w.id = m.warehouse_id
                     WHERE m.comment = %s ORDER BY r.name""", (f'Замовлення #{id}',))
    items = q("""SELECT pi.*, r.name FROM plan_item pi JOIN resource r ON r.id = pi.resource_id
                 WHERE pi.plan_id = %s ORDER BY r.name""", (id,))
    short = any(a['shortage_qty'] > 0 for a in alloc)
    return render_template('order.html', p=p, options=options, alloc=alloc, items=items, moves=moves, short=short)


@app.post('/orders/<int:id>/item')
@need('orders')
def orders_item(id):
    p = get_order(id)
    if not p or p['status'] != 'draft':
        flash('Змінювати можна лише власний кошик (неоформлене замовлення).', 'warning')
        return redirect(url_for('orders'))
    res = to_int(request.form.get('resource_id'))
    raw = request.form.get('delta', '1')
    left = q1('SELECT max_extra(%s, order_items(%s)) AS n', (res, id))['n']
    delta = left if raw == 'max' else (to_int(raw) or 0)
    if delta > 0 and delta > left:
        if left == 0:
            flash('Матеріалів не вистачає — більше додати неможливо.', 'warning')
            return redirect(url_for('orders_view', id=id))
        flash(f'Можна додати лише {left}.', 'warning')
        delta = left
    cur = q1('SELECT quantity FROM plan_item WHERE plan_id = %s AND resource_id = %s', (id, res))
    new = (cur['quantity'] if cur else 0) + delta
    if new <= 0:
        try_exec('DELETE FROM plan_item WHERE plan_id = %s AND resource_id = %s', (id, res))
    elif cur:
        try_exec('UPDATE plan_item SET quantity = %s WHERE plan_id = %s AND resource_id = %s', (new, id, res))
    else:
        try_exec('INSERT INTO plan_item(plan_id, resource_id, quantity) VALUES (%s, %s, %s)', (id, res, new))
    return redirect(url_for('orders_view', id=id) + '#options')


@app.post('/orders/<int:id>/checkout')
@need('orders')
def orders_checkout(id):
    if not get_order(id):
        flash('Замовлення не знайдено.', 'warning')
        return redirect(url_for('orders'))
    # Явна транзакція з точкою збереження:
    #   BEGIN → SAVEPOINT → CALL checkout_order_proc (перевірки + тригер trg_checkout_order списує матеріали)
    #   помилка → ROLLBACK TO SAVEPOINT (списання скасовано) → запис невдалої спроби в аудит → COMMIT
    conn = db()
    try:
        with conn.transaction():
            conn.execute('SAVEPOINT before_checkout')
            try:
                conn.execute('CALL checkout_order_proc(%s, %s)', (id, g.user['id']))
                flash('Замовлення оформлено, матеріали списано зі складу.', 'success')
            except psycopg.Error as e:
                conn.execute('ROLLBACK TO SAVEPOINT before_checkout')
                msg = err_text(e)
                conn.execute("""INSERT INTO audit_log(table_name, row_key, action, new_data, user_id)
                                VALUES ('production_plan', %s, 'FAIL', jsonb_build_object('error', %s::text), %s)""",
                             (str(id), msg, g.user['id']))
                flash(msg, 'danger')
    except psycopg.Error as e:
        flash(err_text(e), 'danger')
    return redirect(url_for('orders_view', id=id))


@app.post('/orders/<int:id>/cancel')
@need('orders')
def orders_cancel(id):
    if get_order(id):
        try_exec("UPDATE production_plan SET status = 'cancelled' WHERE id = %s AND status = 'draft'", (id,),
                 'Замовлення скасовано.')
    return redirect(url_for('orders_view', id=id))


@app.post('/orders/<int:id>/delete')
@need('delete')
def orders_delete(id):
    try_exec("DELETE FROM production_plan WHERE id = %s AND status <> 'done'", (id,), 'Замовлення видалено.')
    return redirect(url_for('orders'))


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, debug=True)
