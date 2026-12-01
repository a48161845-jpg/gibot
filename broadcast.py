"""Рассылка (только владелец бота).

`.рассылка текст` — или ответом на любое сообщение (тогда уйдёт его копия с картинкой/форматированием).
Бот покажет, как выглядит сообщение, и спросит, кому слать: в личку людям, в чаты команд или и туда и туда.
В личку попадут все, кого бот знает, но доставится только тем, кто запускал бота (/start) и его не заблокировал.
"""
import asyncio
import itertools
import logging

from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

import config
import db
from core import cb, cmd, is_owner

log = logging.getLogger("broadcast")
_ids = itertools.count(1)
_drafts = {}   # id черновика -> {"src": сообщение-источник, "caption": текст или None}
_active = {}   # id -> {"stop": bool}
DELAY = 0.06   # ~16 сообщений в секунду — с запасом до лимита Telegram (30/с)


def _kb(did, n_users, n_chats):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"👤 В личку ({n_users})", callback_data=f"bc:go:{did}:u")],
        [InlineKeyboardButton(text=f"💬 В чаты команд ({n_chats})", callback_data=f"bc:go:{did}:c")],
        [InlineKeyboardButton(text="📣 Везде", callback_data=f"bc:go:{did}:a")],
        [InlineKeyboardButton(text="✖️ Отмена", callback_data=f"bc:no:{did}")]])


def _team_chats():
    return [t["chat_id"] for t in config.TEAMS.values() if t["chat_id"]]


async def _user_ids(bot):
    rows = await db.q("SELECT user_id FROM users ORDER BY user_id")
    return [r["user_id"] for r in rows if r["user_id"] != bot.id]


@cmd(".рассылка", perm="owner")
async def c_broadcast(m, args, bot):
    parts = (m.html_text or "").split(None, 1)
    text = parts[1].strip() if len(parts) > 1 else ""
    has_media = any(getattr(m, k, None) for k in ("photo", "video", "animation", "document", "audio", "voice"))
    rep = m.reply_to_message
    if has_media:
        src, caption = m, text           # медиа с подписью в самой команде: подпись = текст после команды (может быть пустой)
    elif text:
        src, caption = None, text
    elif rep:
        src, caption = rep, None
    else:
        return await m.reply("Формат: <code>.рассылка текст</code> или ответом на сообщение, которое нужно разослать.")
    did = next(_ids)
    _drafts[did] = {"src": src, "text": text, "caption": caption}
    await m.reply("📣 <b>Так будет выглядеть сообщение:</b>")
    if src is None:
        await m.answer(text)
    else:
        await bot.copy_message(m.chat.id, src.chat.id, src.message_id, caption=caption)
    users, chats = len(await _user_ids(bot)), len(_team_chats())
    await m.answer("Кому отправить?", reply_markup=_kb(did, users, chats))


async def _send(bot, draft, chat_id):
    src = draft["src"]
    while True:
        try:
            if src is None:
                await bot.send_message(chat_id, draft["text"])
            else:
                await bot.copy_message(chat_id, src.chat.id, src.message_id, caption=draft["caption"])
            return True
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
        except TelegramForbiddenError:
            return False       # не запускал бота / заблокировал
        except Exception as e:
            log.info("broadcast to %s failed: %s", chat_id, e)
            return False


async def _run(bot, did, status, targets):
    draft, flag = _drafts.pop(did), _active[did]
    ok = fail = 0
    for i, chat_id in enumerate(targets, 1):
        if flag["stop"]:
            break
        if await _send(bot, draft, chat_id):
            ok += 1
        else:
            fail += 1
        if i % 40 == 0:
            try:
                await status.edit_text(f"📣 Отправляю… {i}/{len(targets)}", reply_markup=_stop_kb(did))
            except Exception:
                pass
        await asyncio.sleep(DELAY)
    _active.pop(did, None)
    head = "⛔ Рассылка остановлена" if flag["stop"] else "✅ Рассылка завершена"
    try:
        await status.edit_text(f"{head}\nДоставлено: {ok}\nНе доставлено: {fail} (не запускали бота, заблокировали или нет доступа)")
    except Exception:
        pass


def _stop_kb(did):
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⛔ Остановить", callback_data=f"bc:stop:{did}")]])


@cb("bc")
async def on_cb(call, parts, bot):
    if not is_owner(call.from_user.id):
        return await call.answer("Только владелец бота", show_alert=True)
    action, did = parts[1], int(parts[2])
    if action == "stop":
        if did in _active:
            _active[did]["stop"] = True
        return await call.answer("Останавливаю…")
    if did not in _drafts:
        await call.answer("Это черновик устарел — начните заново", show_alert=True)
        return await call.message.delete()
    if action == "no":
        _drafts.pop(did, None)
        await call.message.edit_text("Рассылка отменена.")
        return await call.answer()
    if _active:
        return await call.answer("Другая рассылка ещё идёт", show_alert=True)
    mode = parts[3]
    targets = (_team_chats() if mode in "ca" else []) + (await _user_ids(bot) if mode in "ua" else [])
    if not targets:
        return await call.answer("Некому отправлять", show_alert=True)
    _active[did] = {"stop": False}
    await call.answer()
    await call.message.edit_text(f"📣 Отправляю… 0/{len(targets)}", reply_markup=_stop_kb(did))
    asyncio.create_task(_run(bot, did, call.message, targets))
