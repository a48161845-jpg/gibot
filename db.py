"""Хранилище: онлайн PostgreSQL (asyncpg). Адрес базы — переменная DATABASE_URL в .env."""
import asyncpg

import config

_pool = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(user_id BIGINT PRIMARY KEY, name TEXT, username TEXT);
CREATE INDEX IF NOT EXISTS ix_users_un ON users(username);
CREATE TABLE IF NOT EXISTS members(chat_id BIGINT, user_id BIGINT, PRIMARY KEY(chat_id,user_id));
CREATE TABLE IF NOT EXISTS managed_chats(chat_id BIGINT PRIMARY KEY, title TEXT NOT NULL DEFAULT '',
    added_by BIGINT, notice_state TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS settings(chat_id BIGINT, key TEXT, value TEXT, PRIMARY KEY(chat_id,key));
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS lists(chat_id BIGINT, num INTEGER, template TEXT, state TEXT,
    msg_id BIGINT, mode TEXT DEFAULT 'name', photo TEXT, PRIMARY KEY(chat_id,num));
ALTER TABLE lists ADD COLUMN IF NOT EXISTS kind TEXT DEFAULT 'normal';
ALTER TABLE lists ADD COLUMN IF NOT EXISTS slots TEXT;
ALTER TABLE lists ADD COLUMN IF NOT EXISTS roster_until DOUBLE PRECISION;
UPDATE lists SET roster_until=EXTRACT(EPOCH FROM NOW())+43200
WHERE roster_until IS NULL AND
    (COALESCE(jsonb_array_length(state::jsonb->'players'),0)>0 OR
     COALESCE(state::jsonb->'captain','null'::jsonb)<>'null'::jsonb);
-- сообщения по расписанию: once — в дату/время, daily — каждый день или по дням недели, game — за N часов до каждой игры
CREATE TABLE IF NOT EXISTS sched(id BIGSERIAL PRIMARY KEY, chat_id BIGINT NOT NULL, kind TEXT NOT NULL, dt TEXT, hhmm TEXT,
    days TEXT, hours DOUBLE PRECISION, tags INTEGER NOT NULL DEFAULT 0, premium INTEGER NOT NULL DEFAULT 0,
    text TEXT NOT NULL DEFAULT '', mtype TEXT, fid TEXT, by_id BIGINT);
CREATE INDEX IF NOT EXISTS ix_sched_chat ON sched(chat_id);
CREATE TABLE IF NOT EXISTS sched_sent(sched_id BIGINT, key TEXT, PRIMARY KEY(sched_id,key));
-- ЧС команд: по записи на команду; was_home=1 — команда была основной, moved=1 — перенос основной уже обработан
CREATE TABLE IF NOT EXISTS blacklist(team TEXT, user_id BIGINT, name TEXT, username TEXT, reason TEXT, by_id BIGINT,
    created DOUBLE PRECISION, was_home INTEGER DEFAULT 0, moved INTEGER DEFAULT 0, PRIMARY KEY(team,user_id));
CREATE TABLE IF NOT EXISTS games(id BIGSERIAL PRIMARY KEY, chat_id BIGINT, dt TEXT, descr TEXT, kind TEXT);
CREATE TABLE IF NOT EXISTS poll_tpl(id BIGSERIAL, chat_id BIGINT, name TEXT, question TEXT, options TEXT,
    anon INTEGER DEFAULT 0, multi INTEGER DEFAULT 0, quiz INTEGER DEFAULT 0, correct INTEGER DEFAULT 0,
    once INTEGER DEFAULT 0, PRIMARY KEY(chat_id,name));
CREATE TABLE IF NOT EXISTS poll_sent(game_id BIGINT, tpl TEXT, hours DOUBLE PRECISION, PRIMARY KEY(game_id,tpl,hours));
CREATE TABLE IF NOT EXISTS shop(id BIGSERIAL PRIMARY KEY, chat_id BIGINT, kind TEXT, price DOUBLE PRECISION,
    name TEXT, descr TEXT);
CREATE TABLE IF NOT EXISTS custom(rid BIGSERIAL, chat_id BIGINT, name TEXT, text TEXT, mtype TEXT, fid TEXT,
    mode TEXT DEFAULT 'start', PRIMARY KEY(chat_id,name));
CREATE TABLE IF NOT EXISTS warns(id BIGSERIAL PRIMARY KEY, chat_id BIGINT, user_id BIGINT, reason TEXT,
    until DOUBLE PRECISION, created DOUBLE PRECISION, by_id BIGINT);
CREATE TABLE IF NOT EXISTS history(id BIGSERIAL PRIMARY KEY, chat_id BIGINT, user_id BIGINT, action TEXT,
    reason TEXT, until DOUBLE PRECISION, created DOUBLE PRECISION, by_id BIGINT);
CREATE TABLE IF NOT EXISTS caps(chat_id BIGINT, user_id BIGINT, perms TEXT, PRIMARY KEY(chat_id,user_id));
-- единый баланс: каждый закреплён за основной командой (home), баллы одни на всех
CREATE TABLE IF NOT EXISTS bank(user_id BIGINT PRIMARY KEY, home TEXT NOT NULL, value DOUBLE PRECISION NOT NULL DEFAULT 0,
    absent INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS ix_bank_home ON bank(home);
-- набранные списки: хранятся до конца игры, чтобы работали проверки (кик, запрет записи в две команды)
CREATE TABLE IF NOT EXISTS done_lists(chat_id BIGINT, num INTEGER, ids TEXT, until DOUBLE PRECISION, PRIMARY KEY(chat_id,num));
-- снимок набранного списка: нужен, чтобы кэп мог убрать человека из уже набранного списка
ALTER TABLE done_lists ADD COLUMN IF NOT EXISTS msg_id BIGINT;
ALTER TABLE done_lists ADD COLUMN IF NOT EXISTS state TEXT;
-- что сейчас написано в канале баллов: по каждому сообщению и человеку (чтобы правки кэпов считались разницей)
CREATE TABLE IF NOT EXISTS ch_points(chat_id BIGINT, msg_id BIGINT, user_id BIGINT, value DOUBLE PRECISION NOT NULL,
    PRIMARY KEY(chat_id,msg_id,user_id));
-- как человек подписан в общем списке баллов: ник обновляется не чаще раза в 24 часа, вся работа идёт по id
CREATE TABLE IF NOT EXISTS list_names(user_id BIGINT PRIMARY KEY, label TEXT NOT NULL, ts DOUBLE PRECISION NOT NULL);
-- заявки, пришедшие во время закрытого входа (20:00-21:00), бот примет их после 21:00
CREATE TABLE IF NOT EXISTS join_queue(chat_id BIGINT, user_id BIGINT, ts DOUBLE PRECISION, PRIMARY KEY(chat_id,user_id));
"""


def _pg(sql):
    """Плейсхолдеры ? -> $1, $2, ... (в запросах нет строковых литералов с «?»)."""
    out, n = [], 0
    for ch in sql:
        if ch == "?":
            n += 1
            out.append(f"${n}")
        else:
            out.append(ch)
    return "".join(out)


async def init(dsn=None):
    global _pool
    dsn = dsn or config.DATABASE_URL
    if not dsn:
        raise RuntimeError("Не задан DATABASE_URL (адрес онлайн-базы PostgreSQL) в .env")
    # statement_cache_size=0 — чтобы работало и через pgbouncer (Supabase, Neon и т.п.)
    _pool = await asyncpg.create_pool(dsn, min_size=2, max_size=10, statement_cache_size=0)
    async with _pool.acquire() as c:
        await c.execute(SCHEMA)


async def close():
    if _pool:
        await _pool.close()


async def q(sql, args=()):
    async with _pool.acquire() as c:
        return await c.fetch(_pg(sql), *args)


async def one(sql, args=()):
    async with _pool.acquire() as c:
        return await c.fetchrow(_pg(sql), *args)


async def x(sql, args=()):
    """Выполняет запрос; возвращает число затронутых строк."""
    async with _pool.acquire() as c:
        status = await c.execute(_pg(sql), *args)
    try:
        return int(status.split()[-1])
    except (ValueError, IndexError):
        return 0


async def many(sql, rows):
    """Один запрос с пачкой значений (быстрее, чем цикл из отдельных запросов к онлайн-базе)."""
    rows = list(rows)
    if rows:
        async with _pool.acquire() as c:
            await c.executemany(_pg(sql), rows)


# Настройки и meta читаются при каждой команде — держим их в памяти (бот один, пишет только он сам).
_settings = {}
_meta = {}


async def warm():
    """Подгружает в память настройки, мета и уже известных людей — первые сообщения после запуска идут без запросов."""
    for r in await q("SELECT chat_id, key, value FROM settings"):
        _settings[(r["chat_id"], r["key"])] = r["value"]
    for r in await q("SELECT key, value FROM meta"):
        _meta[r["key"]] = r["value"]
    for r in await q("SELECT user_id, name, username FROM users"):
        _seen[r["user_id"]] = (r["name"], r["username"])
    # «основная команда» проставляется при первом появлении в чате команды — кэшируем только тех, у кого она уже есть
    for r in await q("SELECT m.chat_id, m.user_id FROM members m JOIN bank b ON b.user_id=m.user_id AND b.home<>''"):
        _mem.add((r["chat_id"], r["user_id"]))


async def get_setting(chat_id, key, default=""):
    v = _settings.get((chat_id, key))
    return v if v is not None else default


async def set_setting(chat_id, key, value):
    value = str(value)
    await x("INSERT INTO settings(chat_id,key,value) VALUES(?,?,?) "
            "ON CONFLICT(chat_id,key) DO UPDATE SET value=excluded.value", (chat_id, key, value))
    _settings[(chat_id, key)] = value


async def del_setting(chat_id, key):
    await x("DELETE FROM settings WHERE chat_id=? AND key=?", (chat_id, key))
    _settings.pop((chat_id, key), None)


async def get_meta(key, default=""):
    v = _meta.get(key)
    return v if v is not None else default


async def set_meta(key, value):
    value = str(value)
    await x("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
    _meta[key] = value


_seen = {}
_mem = set()


async def touch_user(uid, name, username):
    """Пишет в базу только если имя/ник изменились."""
    username = username.lower() if username else None
    if _seen.get(uid) == (name, username):
        return
    _seen[uid] = (name, username)
    await x("INSERT INTO users(user_id,name,username) VALUES(?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET name=excluded.name, username=excluded.username", (uid, name, username))


def cached_name(uid):
    """Имя из памяти (или None) — без запроса к базе."""
    r = _seen.get(uid)
    return r[0] if r and r[0] else None


async def add_member(chat_id, uid):
    """True, если человека раньше не знали в этом чате."""
    if (chat_id, uid) in _mem:
        return False
    _mem.add((chat_id, uid))
    new = await x("INSERT INTO members(chat_id,user_id) VALUES(?,?) ON CONFLICT DO NOTHING", (chat_id, uid))
    key = config.team_key(chat_id)
    if key:  # первая команда, где человека увидели, становится его основной
        await x("INSERT INTO bank(user_id,home,value,absent) VALUES(?,?,0,0) "
                "ON CONFLICT(user_id) DO UPDATE SET home=excluded.home WHERE bank.home=''", (uid, key))
    return new > 0


async def remove_member(chat_id, uid):
    _mem.discard((chat_id, uid))
    await x("DELETE FROM members WHERE chat_id=? AND user_id=?", (chat_id, uid))
