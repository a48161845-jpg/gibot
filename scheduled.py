"""Сообщения по расписанию: бот сам пишет в чат в нужное время — с тегами или без, с премиум-эмодзи или без.

  +сообщение 17.10 20:00 [теги] [прем] текст       — один раз в дату и время
  +сообщение ежедневно 18:00 [теги] [прем] текст   — каждый день (или по дням: «пн,ср,пт 18:00»)
  +сообщение за 2ч [теги] [прем] текст             — за 2 часа до каждой игры из расписания («за 30м» — минуты)
Можно ответом на сообщение: тогда уйдёт его копия (с картинкой/гифкой и оформлением).
Без слова «теги» никого не отмечаем, без «прем» эмодзи идут обычные.
  .сообщения — список, -сообщение N — удалить.
"""
import asyncio
import logging
import re
from datetime import datetime, timedelta

import config
import db
import premium_emoji
from core import cmd, esc, hide_owner_tags, mention
from custom import media_of
from games import FMT, now, parse_dt, upcoming

log = logging.getLogger("scheduled")

DAYS = {"пн": 0, "вт": 1, "ср": 2, "чт": 3, "пт": 4, "сб": 5, "вс": 6}
DAY_NAMES = list(DAYS)
LATE = timedelta(minutes=30)  # опоздавшее больше чем на это время (бот был выключен) не отправляем

_TIME = r"(\d{1,2}):(\d{2})"
_DAY = r"(?:пн|вт|ср|чт|пт|сб|вс)"
RX_ONCE = re.compile(rf"\s*(\d{{1,2}}[./]\d{{1,2}})\s+{_TIME}", re.I)
RX_DAILY = re.compile(rf"\s*(?:ежедневно|каждый\s+день)\s+{_TIME}", re.I)
RX_DAYS = re.compile(rf"\s*({_DAY}(?:[,\s]+{_DAY})*)\s+{_TIME}", re.I)
RX_GAME = re.compile(r"\s*за\s+(\d+(?:[.,]\d+)?)\s*(ч|час\w*|м|мин\w*)(?=\s|$)", re.I)
RX_FLAG = re.compile(r"\s*(с\s+тегами|без\s+тегов|тегами|теги|тег|без\s+прем(?:иум)?|прем(?:иум)?)(?=\s|$)", re.I)


def _hhmm(h, m):
    h, m = int(h), int(m)
    return f"{h:02d}:{m:02d}" if 0 <= h < 24 and 0 <= m < 60 else None


def parse_head(body):
    """Время + флаги в начале текста команды -> (описание, остаток) или (None, текст ошибки)."""
    spec, rest = None, body
    if mt := RX_ONCE.match(body):
        dt = parse_dt(mt.group(1), f"{mt.group(2)}:{mt.group(3)}")
        if not dt:
            return None, "Не понял дату или время."
        if dt < now() - timedelta(minutes=1):
            return None, "Это время уже прошло."
        spec, rest = {"kind": "once", "dt": dt.strftime(FMT)}, body[mt.end():]
    elif mt := RX_DAILY.match(body):
        t = _hhmm(mt.group(1), mt.group(2))
        spec, rest = {"kind": "daily", "hhmm": t, "days": ""}, body[mt.end():]
        if not t:
            return None, "Не понял время."
    elif mt := RX_DAYS.match(body):
        t = _hhmm(mt.group(2), mt.group(3))
        days = sorted({DAYS[d.lower()] for d in re.findall(_DAY, mt.group(1), re.I)})
        if not t:
            return None, "Не понял время."
        spec, rest = {"kind": "daily", "hhmm": t, "days": ",".join(map(str, days))}, body[mt.end():]
    elif mt := RX_GAME.match(body):
        n = float(mt.group(1).replace(",", "."))
        hours = n if mt.group(2).lower().startswith("ч") else n / 60
        if not 0 < hours <= 24 * 14:
            return None, "Не понял, за сколько до игры."
        spec, rest = {"kind": "game", "hours": hours}, body[mt.end():]
    if not spec:
        return None, "Не понял, когда отправлять."
    spec["tags"] = spec["premium"] = 0
    while mt := RX_FLAG.match(rest):
        w = re.sub(r"\s+", " ", mt.group(1).lower())
        if w.startswith("без"):
            pass
        elif w.startswith("прем"):
            spec["premium"] = 1
        else:
            spec["tags"] = 1
        rest = rest[mt.end():]
    return spec, rest.strip()


HOWTO = ("Формат:\n"
         "<code>+сообщение 17.10 20:00 теги прем Текст</code> — один раз\n"
         "<code>+сообщение ежедневно 18:00 Текст</code> или <code>пн,ср 18:00</code> — повторять\n"
         "<code>+сообщение за 2ч Текст</code> — за 2 часа до каждой игры\n"
         "Слово <b>теги</b> — отметить всех участников, <b>прем</b> — с премиум-эмодзи (без них — обычные). "
         "Можно ответом на сообщение — уйдёт его копия.")


def describe(r):
    if r["kind"] == "once":
        when = datetime.strptime(r["dt"], FMT).strftime("%d.%m %H:%M")
    elif r["kind"] == "daily":
        days = ",".join(DAY_NAMES[int(d)] for d in r["days"].split(",")) if r["days"] else "ежедневно"
        when = f"{days} {r['hhmm']}"
    else:
        h = r["hours"]
        when = "за " + (f"{h:g} ч" if h >= 1 or h == 0 else f"{round(h * 60)} мин") + " до игры"
    return when + (" · 🏷 теги" if r["tags"] else "") + (" · ✨ прем" if r["premium"] else "")


@cmd("+сообщение", "+смс", perm="games")
async def c_add(m, args, bot):
    parts = (m.html_text or "").split(None, 1)
    body = parts[1] if len(parts) > 1 else ""
    spec, rest = parse_head(body)
    if not spec:
        return await m.reply(f"{rest}\n\n{HOWTO}")
    rep = m.reply_to_message
    mtype, fid = media_of(m)
    text = rest
    if not mtype and not text and rep:  # текст/медиа берём из сообщения, на которое ответили
        mtype, fid = media_of(rep)
        text = rep.html_text or ""
    if not text and not mtype:
        return await m.reply(f"Нет текста сообщения.\n\n{HOWTO}")
    if len(text) > 3900:
        return await m.reply("Слишком длинный текст.")
    row = await db.one(
        "INSERT INTO sched(chat_id,kind,dt,hhmm,days,hours,tags,premium,text,mtype,fid,by_id) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?) RETURNING id",
        (m.chat.id, spec["kind"], spec.get("dt"), spec.get("hhmm"), spec.get("days"), spec.get("hours"),
         spec["tags"], spec["premium"], text, mtype, fid, m.from_user.id))
    schedule = dict.fromkeys(("dt", "hhmm", "days", "hours"))
    schedule.update(spec)
    await m.reply(f"✅ Сообщение №{row['id']} запланировано: {describe(schedule)}\n"
                  f"Список: <code>.сообщения</code> · удалить: <code>-сообщение {row['id']}</code>")


def _preview(r):
    t = re.sub(r"<[^>]+>", "", r["text"] or "").replace("\n", " ").strip()
    t = (f"[{r['mtype']}] " if r["mtype"] else "") + (t[:50] + "…" if len(t) > 50 else t)
    return esc(t) if t else "—"


@cmd(".сообщения", perm="games")
async def c_list(m, args, bot):
    rows = await db.q("SELECT * FROM sched WHERE chat_id=? ORDER BY id", (m.chat.id,))
    if not rows:
        return await m.reply("Сообщений по расписанию нет.\n\n" + HOWTO)
    text = "⏰ <b>Сообщения по расписанию:</b>\n" + "\n".join(f"№{r['id']} · {describe(r)}\n   {_preview(r)}" for r in rows)
    await m.reply(text[:4000] + "\n\nУдалить: <code>-сообщение N</code>")


@cmd("-сообщение", "-смс", perm="games")
async def c_del(m, args, bot):
    a = (args or "").strip()
    if not a.isdigit():
        return await m.reply("Формат: <code>-сообщение 3</code> (номер из <code>.сообщения</code>)")
    if not await db.x("DELETE FROM sched WHERE id=? AND chat_id=?", (int(a), m.chat.id)):
        return await m.reply("Такого сообщения нет.")
    await db.x("DELETE FROM sched_sent WHERE sched_id=?", (int(a),))
    await m.reply("🗑 Удалено.")


# ---------- отправка ----------
_SENDERS = ("photo", "video", "animation", "document", "audio", "voice", "sticker", "video_note")


async def _send_main(bot, chat, r, text):
    if not r["mtype"]:
        return await bot.send_message(chat, text)
    send = getattr(bot, f"send_{r['mtype']}")
    if r["mtype"] in ("sticker", "video_note"):
        msg = await send(chat, r["fid"])
        return await bot.send_message(chat, text) if text else msg
    return await send(chat, r["fid"], caption=text or None)


async def tag_people(bot, chat, reply_to=None):
    limit = max(int(float(await db.get_setting(chat, "tag_limit", "5"))), 1)
    delay = float(await db.get_setting(chat, "tag_delay", "2"))
    rows = await db.q("SELECT m.user_id, u.name FROM members m LEFT JOIN users u ON u.user_id=m.user_id WHERE m.chat_id=?", (chat,))
    people = [r for r in rows if r["user_id"] != bot.id and r["user_id"] not in config.OWNER_IDS]
    for i in range(0, len(people), limit):
        part = " ".join(mention(r["user_id"], r["name"] or "·") for r in people[i:i + limit])
        await bot.send_message(chat, hide_owner_tags("📣 " + part), reply_to_message_id=reply_to,
                               allow_sending_without_reply=True)
        await asyncio.sleep(delay)


async def send_job(bot, r):
    chat, text = r["chat_id"], r["text"] or ""
    if r["premium"]:
        main = await _send_main(bot, chat, r, text)
        if r["tags"]:
            await tag_people(bot, chat, main.message_id)
    else:
        with premium_emoji.disabled():  # обычные эмодзи: словарь не применяем, свои премиум-эмодзи в тексте заменяем на обычные
            main = await _send_main(bot, chat, r, premium_emoji.strip_custom(text))
            if r["tags"]:
                await tag_people(bot, chat, main.message_id)


async def _claim(sched_id, key):
    """True, если это срабатывание ещё не отправлялось (отметка ставится до отправки — второй раз не уйдёт)."""
    return await db.x("INSERT INTO sched_sent VALUES(?,?) ON CONFLICT DO NOTHING", (sched_id, key)) > 0


async def _fire(bot, r, key):
    if not await _claim(r["id"], key):
        return
    try:
        await send_job(bot, r)
    except Exception:
        log.exception("scheduled message %s failed", r["id"])


async def run_due(bot):
    n = now()
    for r in await db.q("SELECT * FROM sched ORDER BY id"):
        try:
            if r["kind"] == "once":
                dt = datetime.strptime(r["dt"], FMT)
                if dt <= n:
                    if n - dt <= LATE:
                        await _fire(bot, r, "once")
                    await db.x("DELETE FROM sched WHERE id=?", (r["id"],))
                    await db.x("DELETE FROM sched_sent WHERE sched_id=?", (r["id"],))
            elif r["kind"] == "daily":
                due = datetime.strptime(f"{n:%Y-%m-%d} {r['hhmm']}", FMT)
                days = {int(d) for d in r["days"].split(",")} if r["days"] else None
                if due <= n <= due + LATE and (days is None or n.weekday() in days):
                    await _fire(bot, r, f"{n:%Y-%m-%d}")
            else:
                for g in await upcoming(r["chat_id"]):
                    left = (datetime.strptime(g["dt"], FMT) - n).total_seconds() / 3600
                    if r["hours"] - 0.5 < left <= r["hours"]:
                        await _fire(bot, r, f"g{g['id']}")
        except Exception:
            log.exception("scheduled run %s", r["id"])
    if n.minute == 0:  # раз в час чистим отметки удалённых сообщений
        await db.x("DELETE FROM sched_sent WHERE sched_id NOT IN (SELECT id FROM sched)")
