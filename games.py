"""Расписание игр, календарь картинкой и опросы."""
import asyncio
import calendar
import io
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto

import config
import db
from core import cb, cmd, esc

log = logging.getLogger("games")

try:
    TZ = ZoneInfo(config.TZ_NAME)
except ZoneInfoNotFoundError:
    # нет базы часовых поясов (например, Termux) — берём фиксированное смещение
    TZ = timezone(timedelta(hours=config.TZ_OFFSET_HOURS))
FMT = "%Y-%m-%d %H:%M"
MONTHS = ["", "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"]
WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]

PALETTE = {
    "Стандарт": None, "Красный": (235, 87, 87), "Оранжевый": (242, 153, 74), "Жёлтый": (242, 201, 76),
    "Зелёный": (39, 174, 96), "Голубой": (86, 204, 242), "Синий": (47, 128, 237),
    "Фиолетовый": (155, 81, 224), "Розовый": (240, 98, 146), "Серый": (110, 110, 120),
}


def now():
    return datetime.now(TZ).replace(tzinfo=None)


def parse_dt(d, t):
    try:
        day, mon = [int(x) for x in re.split(r"[./]", d)[:2]]
        hh, mm = [int(x) for x in t.split(":")[:2]]
        n = now()
        dt = datetime(n.year, mon, day, hh, mm)
        if dt < n - timedelta(days=1):
            dt = dt.replace(year=n.year + 1)
        return dt
    except ValueError:
        return None


async def upcoming(chat_id):
    return await db.q("SELECT * FROM games WHERE chat_id=? AND dt>=? ORDER BY dt", (chat_id, now().strftime(FMT)))


@cmd("+игра", perm="games")
async def c_add(m, args, bot):
    p = (args or "").split(None, 2)
    dt = parse_dt(p[0], p[1]) if len(p) >= 2 else None
    if not dt:
        return await m.reply("Формат: <code>+игра 17.10 20:00 описание</code>")
    descr = p[2] if len(p) > 2 else ""
    await db.x("INSERT INTO games(chat_id,dt,descr) VALUES(?,?,?)", (m.chat.id, dt.strftime(FMT), descr))
    await m.reply(f"✅ Игра добавлена: <b>{dt:%d.%m %H:%M}</b> {esc(descr)}")


def _game_line(r):
    dt = datetime.strptime(r["dt"], FMT)
    return f"• {dt:%d.%m %H:%M} — {esc(r['descr'] or 'Голодные игры')}"


@cmd(".расп")
async def c_schedule(m, args, bot):
    rows = await upcoming(m.chat.id)
    if not rows:
        return await m.reply("Игр в расписании нет.")
    await m.reply("\n".join(["📅 <b>Расписание:</b>"] + [_game_line(r) for r in rows]))


@cmd(".отменить", perm="games")
async def c_cancel(m, args, bot):
    p = (args or "").split()
    dt = parse_dt(p[0], p[1]) if len(p) >= 2 else None
    if not dt:
        return await m.reply("Формат: <code>.отменить 17.10 20:00</code>")
    if not await db.x("DELETE FROM games WHERE chat_id=? AND dt=?", (m.chat.id, dt.strftime(FMT))):
        return await m.reply("Такой игры нет.")
    await m.reply("🗑 Игра удалена.")


# ---------- календарь ----------
FONT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")

THEMES = {  # цвета по времени года: фон (верх, низ), акцент заголовков, цвет дней с играми
    "winter": {"name": "Зима", "emoji": "❄️", "bg": ((14, 24, 48), (30, 54, 92)), "accent": (150, 200, 255), "game": (52, 132, 240)},
    "spring": {"name": "Весна", "emoji": "🌸", "bg": ((18, 44, 38), (38, 86, 66)), "accent": (255, 188, 214), "game": (226, 88, 144)},
    "summer": {"name": "Лето", "emoji": "☀️", "bg": ((12, 52, 82), (26, 100, 128)), "accent": (255, 214, 110), "game": (236, 126, 44)},
    "autumn": {"name": "Осень", "emoji": "🍂", "bg": ((40, 22, 16), (90, 48, 26)), "accent": (255, 190, 110), "game": (214, 100, 40)},
}
PAST_RGB = (92, 98, 112)


def season_of(month):
    return ("winter", "spring", "summer", "autumn")[month % 12 // 3]


def shift_month(year, month, delta):
    y, m = divmod(year * 12 + month - 1 + delta, 12)
    return y, m + 1


async def _month_games(chat_id, year, month):
    y2, m2 = shift_month(year, month, 1)
    return await db.q("SELECT dt,descr FROM games WHERE chat_id=? AND dt>=? AND dt<? ORDER BY dt",
                      (chat_id, f"{year}-{month:02d}-01", f"{y2}-{m2:02d}-01"))


_fonts = {}


def _font(size, bold=True):
    from PIL import ImageFont
    key = (size, bold)
    if key not in _fonts:
        name = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
        try:
            _fonts[key] = ImageFont.truetype(os.path.join(FONT_DIR, name), size)
        except OSError:
            log.warning("нет шрифта %s в папке fonts", name)
            _fonts[key] = ImageFont.load_default(size=size)
    return _fonts[key]


def render_calendar(year, month, games, today, game_rgb=None, past_rgb=None):
    """Картинка месяца: ровная сетка, число в углу клетки, время игр — по центру. Рисуется в 2x и сжимается (гладкие края)."""
    from PIL import Image, ImageDraw
    th = THEMES[season_of(month)]
    game_rgb, past_rgb = game_rgb or th["game"], past_rgb or PAST_RGB
    days = {}
    for r in games:
        d = datetime.strptime(r["dt"], FMT)
        days.setdefault(d.day, []).append(d.strftime("%H:%M"))

    weeks = calendar.Calendar().monthdatescalendar(year, month)
    s = 2
    cw, ch, gap, pad, top = 128, 112, 10, 36, 196
    W = pad * 2 + cw * 7 + gap * 6
    H = top + len(weeks) * (ch + gap) - gap + 92

    c1, c2 = th["bg"]
    img = Image.composite(Image.new("RGB", (W * s, H * s), c2), Image.new("RGB", (W * s, H * s), c1),
                          Image.linear_gradient("L").resize((W * s, H * s)))
    d = ImageDraw.Draw(img, "RGBA")

    def text(x, y, value, size, fill, anchor="mm", bold=True):
        d.text((x * s, y * s), value, font=_font(size * s, bold), fill=fill, anchor=anchor)

    def box(x0, y0, x1, y1, radius, **kw):
        if "width" in kw:
            kw["width"] *= s
        d.rounded_rectangle((x0 * s, y0 * s, x1 * s, y1 * s), radius=radius * s, **kw)

    text(W / 2, 58, f"{MONTHS[month]} {year}", 52, (255, 255, 255))
    text(W / 2, 108, f"Голодные игры · {th['name']}", 24, th["accent"], bold=False)
    for i, wd in enumerate(WEEKDAYS):
        text(pad + i * (cw + gap) + cw / 2, 166, wd, 24, (255, 150, 160) if i >= 5 else th["accent"])

    for row, week in enumerate(weeks):
        for col, day in enumerate(week):
            x, y = pad + col * (cw + gap), top + row * (ch + gap)
            if day.month != month:  # дни соседних месяцев — бледные
                box(x, y, x + cw, y + ch, 18, fill=(255, 255, 255, 8))
                text(x + 16, y + 34, str(day.day), 24, (255, 255, 255, 60), "ls", bold=False)
                continue
            times = days.get(day.day)
            fill = (255, 255, 255, 26)
            if times:
                fill = (past_rgb if day < today else game_rgb) + (255,)
            box(x, y, x + cw, y + ch, 18, fill=fill)
            if day == today:
                box(x, y, x + cw, y + ch, 18, outline=(255, 255, 255, 255), width=4)
            color = (255, 170, 178) if col >= 5 and not times else (255, 255, 255)
            text(x + 16, y + 40, str(day.day), 30, color, "ls")
            if times:
                shown = times[:2]
                if len(times) > 2:
                    shown = [times[0], f"ещё {len(times) - 1}"]
                for i, t in enumerate(shown):
                    text(x + cw / 2, y + (78 if len(shown) == 1 else 66 + i * 27), t,
                         28 if len(shown) == 1 else 22, (255, 255, 255))

    ly = H - 42
    box(pad, ly - 13, pad + 26, ly + 13, 7, fill=game_rgb + (255,))
    text(pad + 38, ly, "игра", 22, (255, 255, 255), "lm", bold=False)
    box(pad + 130, ly - 13, pad + 156, ly + 13, 7, fill=past_rgb + (255,))
    text(pad + 168, ly, "прошла", 22, (255, 255, 255), "lm", bold=False)
    box(pad + 292, ly - 13, pad + 318, ly + 13, 7, outline=(255, 255, 255, 255), width=3)
    text(pad + 330, ly, "сегодня", 22, (255, 255, 255), "lm", bold=False)
    text(W - pad, ly, f"Игр в месяце: {len(games)}", 22, th["accent"], "rm")

    buf = io.BytesIO()
    img.reduce(s).save(buf, "PNG")
    return buf.getvalue()


_photo_cache = {}  # всё, что влияет на картинку -> file_id уже загруженной в Telegram


async def _calendar(chat_id, year, month):
    """(фото: file_id или файл, подпись, кнопки, ключ кэша)."""
    games = await _month_games(chat_id, year, month)
    today = now().date()
    rgb = [PALETTE.get(await db.get_setting(chat_id, k, "Стандарт")) for k in ("col_game", "col_past")]
    key = (year, month, today, tuple(g["dt"] for g in games), tuple(rgb))
    photo = _photo_cache.get(key)
    if not photo:  # рисуем в отдельном потоке, чтобы бот не «замирал»
        png = await asyncio.to_thread(render_calendar, year, month, games, today, *rgb)
        photo = BufferedInputFile(png, "calendar.png")

    lines = [f"{THEMES[season_of(month)]['emoji']} <b>{MONTHS[month]} {year}</b>"]
    lines += [_game_line(r) for r in games] or ["Игр в этом месяце нет."]
    while len("\n".join(lines)) > 1000:  # режем по строкам, чтобы не порвать разметку
        lines = lines[:-2] + ["…"]

    def btn(label, y, m):
        return InlineKeyboardButton(text=label, callback_data=f"cal:{y}:{m}")

    prev, nxt = shift_month(year, month, -1), shift_month(year, month, 1)
    kb = [[btn(f"◀️ {MONTHS[prev[1]]}", *prev), btn(f"{MONTHS[nxt[1]]} ▶️", *nxt)]]
    if (year, month) != (today.year, today.month):
        kb.append([btn("📍 Текущий месяц", today.year, today.month)])
    return photo, "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb), key


def _remember_photo(key, msg):
    photos = getattr(msg, "photo", None)
    if photos:
        if len(_photo_cache) > 100:
            _photo_cache.clear()
        _photo_cache[key] = photos[-1].file_id


@cmd(".календарь")
async def c_calendar(m, args, bot):
    n = now()
    year, month = n.year, n.month
    if (args or "").strip().lower().startswith(("след", "+")):
        year, month = shift_month(year, month, 1)
    photo, caption, kb, key = await _calendar(m.chat.id, year, month)
    _remember_photo(key, await m.answer_photo(photo, caption=caption, reply_markup=kb))


@cb("cal")
async def on_calendar(call, parts, bot):
    year, month = int(parts[1]), int(parts[2])
    if not 2000 <= year <= 2100 or not 1 <= month <= 12:
        return await call.answer()
    await call.answer()
    photo, caption, kb, key = await _calendar(call.message.chat.id, year, month)
    try:
        msg = await call.message.edit_media(InputMediaPhoto(media=photo, caption=caption, parse_mode="HTML"),
                                            reply_markup=kb)
        _remember_photo(key, msg)
    except TelegramBadRequest as e:
        if "not modified" not in str(e):
            raise


# ---------- опросы ----------
PRIZE = "приз"  # служебный шаблон: опрос на приз, меняется в настройках опросов
PRIZE_QUESTION = "🏆 Выберите приз за победу"
PRIZE_OPTIONS = ["Антитаргет", "400 евро", "Преф"]


async def prize_template(chat_id):
    """Шаблон опроса на приз этого чата (создаётся со стандартными вариантами при первом обращении)."""
    sql = "SELECT * FROM poll_tpl WHERE chat_id=? AND name=?"
    row = await db.one(sql, (chat_id, PRIZE))
    if not row:
        await db.x("INSERT INTO poll_tpl(chat_id,name,question,options) VALUES(?,?,?,?) ON CONFLICT DO NOTHING",
                   (chat_id, PRIZE, PRIZE_QUESTION, json.dumps(PRIZE_OPTIONS, ensure_ascii=False)))
        row = await db.one(sql, (chat_id, PRIZE))
    return row


async def send_template(bot, chat_id, tpl, game=None):
    """Отправляет опрос по шаблону. Обычные шаблоны идут в привязанный канал, опрос на приз — в этот чат."""
    prize = tpl["name"] == PRIZE
    channel = "" if prize else await db.get_setting(chat_id, "poll_channel", "")
    target = int(channel) if channel else chat_id
    question = tpl["question"]
    if game:
        dt = datetime.strptime(game["dt"], FMT)
        info = (f"{dt:%H:%M}", f"{dt:%d.%m}", game["descr"] or "")
    else:
        info = ("", "", "")
    for key, value in zip(("{time}", "{date}", "{desc}"), info):
        question = question.replace(key, value)
    options = json.loads(tpl["options"])
    kw = dict(is_anonymous=bool(tpl["anon"]))
    if tpl["quiz"]:
        kw.update(type="quiz", correct_option_ids=[min(tpl["correct"], len(options) - 1)])
    else:
        kw.update(allows_multiple_answers=bool(tpl["multi"]))
    msg = await bot.send_poll(target, question.strip()[:300] or "Опрос", options, **kw)
    if prize or await db.get_setting(chat_id, "auto_pin", "1") == "1":  # опрос на приз закрепляется всегда
        await pin(bot, target, msg.message_id)
    return msg


async def pin(bot, chat_id, message_id):
    """Закрепляет сообщение; если у бота нет права закреплять — молча пропускает."""
    try:
        await bot.pin_chat_message(chat_id, message_id)
    except Exception as e:
        log.info("pin failed: %s", e)


@cmd(".опрос", perm="games")
async def c_poll(m, args, bot):
    name = (args or "").strip()
    if name.lower() == PRIZE:
        return await c_prize(m, "", bot)
    tpl = await db.one("SELECT * FROM poll_tpl WHERE chat_id=? AND name=?", (m.chat.id, name))
    if not tpl:
        rows = await db.q("SELECT name FROM poll_tpl WHERE chat_id=? AND name<>? ORDER BY id", (m.chat.id, PRIZE))
        names = ", ".join(r["name"] for r in rows) or "нет шаблонов (создайте в .настройки → Опросы)"
        return await m.reply(f"Формат: <code>.опрос имя_шаблона</code>\nШаблоны: {esc(names)}")
    games = await upcoming(m.chat.id)
    await send_template(bot, m.chat.id, tpl, games[0] if games else None)


@cmd(".приз", ".призы", perm="games")
async def c_prize(m, args, bot):
    games = await upcoming(m.chat.id)
    await send_template(bot, m.chat.id, await prize_template(m.chat.id), games[0] if games else None)


async def run_auto_polls(bot):
    n = now()
    chats = await db.q("SELECT DISTINCT chat_id FROM games WHERE dt>=?", (n.strftime(FMT),))
    for c in chats:
        chat = c["chat_id"]
        if await db.get_setting(chat, "auto_polls", "1") != "1":
            continue
        timers = sorted({float(x) for x in (await db.get_setting(chat, "timers", "")).split(",") if x.strip()}, reverse=True)
        if not timers:
            continue
        tpls = await db.q("SELECT * FROM poll_tpl WHERE chat_id=? AND name<>? ORDER BY id", (chat, PRIZE))
        if not tpls:
            continue
        queue = await db.get_setting(chat, "queue", "0") == "1"
        for g in await upcoming(chat):
            left = (datetime.strptime(g["dt"], FMT) - n).total_seconds() / 3600
            for idx, h in enumerate(timers):
                if not (h - 0.5 < left <= h):
                    continue
                for t in [tpls[idx % len(tpls)]] if queue else tpls:
                    # сначала отмечаем отправку: если отметка уже есть, опрос второй раз не уйдёт
                    if not await db.x("INSERT INTO poll_sent VALUES(?,?,?) ON CONFLICT DO NOTHING", (g["id"], t["name"], h)):
                        continue
                    try:
                        await send_template(bot, chat, t, g)
                    except Exception:
                        log.exception("auto poll failed")
