import asyncio
import json
import logging
import time
from datetime import datetime, timedelta
from types import SimpleNamespace

import blacklist
import config
import db
from core import cmd, esc, is_bot_owner, mention, user_name
from games import FMT, now, run_auto_polls

log = logging.getLogger("sync")
HEALTH_CHECK_INTERVAL = 5 * 60

BOT_RIGHT_LABELS = {
    "can_change_info": "Изменять информацию о группе",
    "can_delete_messages": "Удалять сообщения",
    "can_restrict_members": "Блокировать участников (бан, мут, кик и разбан владельца бота)",
    "can_invite_users": "Приглашать участников и принимать заявки",
    "can_pin_messages": "Закреплять сообщения",
    "can_promote_members": "Назначать владельца бота администратором",
    "can_manage_video_chats": "Управлять видеочатами",
}
OWNER_ADMIN_RIGHTS = {
    "can_change_info": True,
    "can_delete_messages": True,
    "can_invite_users": True,
    "can_restrict_members": True,
    "can_pin_messages": True,
    "can_promote_members": True,
    "can_manage_video_chats": True,
}
BASE_BOT_RIGHTS = ("can_restrict_members", "can_invite_users", "can_pin_messages")


async def team_list_ids(chat_id):
    from lists import list_ids
    return await list_ids(chat_id)


async def window_active(chat_id):
    window = int(await db.get_setting(chat_id, "kick_window", "60") or 60) * 60
    n = now()
    since = (n - timedelta(minutes=config.GAME_LENGTH_MIN)).strftime(FMT)  # прошедшие игры не смотрим
    for g in await db.q("SELECT dt FROM games WHERE chat_id=? AND dt>=?", (chat_id, since)):
        left = (datetime.strptime(g["dt"], FMT) - n).total_seconds()
        if -config.GAME_LENGTH_MIN * 60 <= left <= window:  # игра идёт GAME_LENGTH_MIN минут (20:00–21:00)
            return True
    return False


async def _report_bot_setup(bot, chat_id, actor, missing, errors=()):
    signature = json.dumps({"missing": missing, "errors": list(errors)}, sort_keys=True)
    previous = await db.one("SELECT notice_state FROM managed_chats WHERE chat_id=?", (chat_id,))
    if previous and previous["notice_state"] == signature:
        return
    who = mention(actor.id, actor.full_name) if actor else "Администратор"
    if missing:
        lines = [f"{who}, для работы бота нужны права администратора:"]
    else:
        lines = [f"{who}, не удалось завершить настройку прав владельца бота:"]
    lines.extend(f"• {BOT_RIGHT_LABELS[right]}" for right in missing)
    if errors:
        lines.extend(f"• Не удалось назначить владельца бота: {esc(error)}" for error in errors)
    try:
        await bot.send_message(chat_id, "\n".join(lines))
        await db.x("INSERT INTO managed_chats(chat_id,notice_state) VALUES(?,?) "
                   "ON CONFLICT(chat_id) DO UPDATE SET notice_state=excluded.notice_state", (chat_id, signature))
    except Exception:
        log.exception("could not report missing bot rights in chat %s", chat_id)


async def ensure_owner_admin(bot, chat_id, actor=None, bot_member=None):
    """Promote configured bot owners and set their Telegram admin title."""
    if bot_member is None:
        try:
            bot_member = await bot.get_chat_member(chat_id, bot.id)
        except Exception:
            log.exception("could not inspect bot rights in chat %s", chat_id)
            required = [right for right in BOT_RIGHT_LABELS
                        if config.OWNER_IDS or right in BASE_BOT_RIGHTS]
            await _report_bot_setup(bot, chat_id, actor, required)
            return

    required = {right: label for right, label in BOT_RIGHT_LABELS.items()
                if config.OWNER_IDS or right in BASE_BOT_RIGHTS}
    missing = [right for right in required
               if bot_member.status != "administrator" or not getattr(bot_member, right, False)]
    if missing:
        await _report_bot_setup(bot, chat_id, actor, missing)
        return

    errors = []
    for uid in config.OWNER_IDS:
        try:
            member = await bot.get_chat_member(chat_id, uid)
            if member.status in ("left", "kicked") or (
                member.status == "restricted" and not getattr(member, "is_member", False)
            ):
                continue
            needs_promotion = member.status != "creator" and (
                member.status != "administrator"
                or any(not getattr(member, right, False) for right in OWNER_ADMIN_RIGHTS)
            )
            if needs_promotion:
                await bot.promote_chat_member(chat_id, uid, **OWNER_ADMIN_RIGHTS)
            if member.status != "creator" and getattr(member, "custom_title", None) != "tex.adm":
                try:
                    await bot.set_chat_administrator_custom_title(chat_id, uid, "tex.adm")
                except Exception as e:
                    log.warning("could not set bot owner admin title for %s in chat %s: %s", uid, chat_id, e)
                    errors.append(f"{uid} (tex.adm): {e}")
        except Exception as e:
            log.exception("could not promote bot owner %s in chat %s", uid, chat_id)
            errors.append(f"{uid}: {e}")
    if errors:
        await _report_bot_setup(bot, chat_id, actor, (), errors)
    else:
        await db.x("UPDATE managed_chats SET notice_state='' WHERE chat_id=?", (chat_id,))


async def _restore_banned_owners(bot, chat_id):
    for uid in config.OWNER_IDS:
        try:
            member = await bot.get_chat_member(chat_id, uid)
        except Exception:
            log.exception("could not check bot owner %s in chat %s", uid, chat_id)
            continue
        if member.status != "kicked":
            continue
        try:
            await bot.unban_chat_member(chat_id, uid, only_if_banned=True)
            user = member.user
            tag = f"@{user.username}" if user.username else mention(uid, user.full_name)
            await bot.send_message(chat_id, f"⚠️ Владельца бота {tag} нельзя банить. Бан снят.")
        except Exception:
            log.exception("could not restore bot owner %s in chat %s", uid, chat_id)


async def check_group_health(bot, chat_id, actor=None):
    """Recheck bot permissions and configured owner bans in a tracked group."""
    try:
        bot_member = await bot.get_chat_member(chat_id, bot.id)
    except Exception:
        log.exception("could not inspect bot membership in chat %s", chat_id)
        return
    if bot_member.status in ("left", "kicked"):
        await db.x("DELETE FROM managed_chats WHERE chat_id=?", (chat_id,))
        return
    await _restore_banned_owners(bot, chat_id)
    await ensure_owner_admin(bot, chat_id, actor, bot_member)


async def check_managed_chats(bot):
    for row in await db.q("SELECT chat_id, added_by FROM managed_chats ORDER BY chat_id"):
        actor = None
        if row["added_by"]:
            actor = SimpleNamespace(id=row["added_by"], full_name=await user_name(row["added_by"]))
        try:
            await check_group_health(bot, row["chat_id"], actor)
        except Exception:
            log.exception("group health check failed for chat %s", row["chat_id"])
        await asyncio.sleep(0.2)


async def on_my_chat_member(upd, bot):
    """Check bot permissions when it is added to a group or promoted."""
    if upd.chat.type not in ("group", "supergroup"):
        return
    if upd.new_chat_member.user.id != bot.id:
        return
    if upd.new_chat_member.status in ("left", "kicked"):
        await db.x("DELETE FROM managed_chats WHERE chat_id=?", (upd.chat.id,))
        return
    await db.x("INSERT INTO managed_chats(chat_id,title,added_by) VALUES(?,?,?) "
               "ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title, "
               "added_by=COALESCE(excluded.added_by,managed_chats.added_by)",
               (upd.chat.id, upd.chat.title or "", upd.from_user.id if upd.from_user else None))
    await check_group_health(bot, upd.chat.id, upd.from_user)


def join_closed():
    """С 20:00 до 21:00 (МСК) идут Голодные игры — вход в команды закрыт."""
    n = now()
    return config.JOIN_CLOSE_FROM <= n.hour * 60 + n.minute < config.JOIN_CLOSE_TO


async def belongs_to_other(chat_id, uid):
    """Человек состоит в противоположной команде: закреплён за ней (основная команда),
    а если основной команды ещё нет — просто состоит в её чате."""
    key = config.team_key(chat_id)
    other_key = config.other_team(key)
    b = await db.one("SELECT home FROM bank WHERE user_id=?", (uid,))
    if b:
        return b["home"] == other_key
    oc = config.TEAMS[other_key]["chat_id"]
    return bool(oc and await db.one("SELECT 1 FROM members WHERE chat_id=? AND user_id=?", (oc, uid)))


async def _kick_from(bot, chat, uids, text_fn, kicked, errors):
    """Исключает людей из чата chat (кроме админов Telegram, кэпов этого чата, создателя и бота)."""
    safe = (set(config.OWNER_IDS) | set(config.GROUP_OWNER_IDS) | {bot.id}
            | {r["user_id"] for r in await db.q("SELECT user_id FROM caps WHERE chat_id=?", (chat,))})
    uids = [u for u in uids if u not in safe]
    if not uids:
        return
    try:
        admins = {a.user.id for a in await bot.get_chat_administrators(chat)}
    except Exception:
        admins = set()
    for uid in uids:
        if uid in admins:
            continue
        try:
            mem = await bot.get_chat_member(chat, uid)
        except Exception:
            continue
        if mem.status in ("left", "kicked"):  # в базе числился, а в чате его уже нет — больше не проверяем
            await db.remove_member(chat, uid)
            continue
        if mem.status not in ("member", "restricted"):
            continue
        try:
            await bot.ban_chat_member(chat, uid)
            await bot.unban_chat_member(chat, uid, only_if_banned=True)
        except Exception as e:
            log.warning("kick failed %s: %s", uid, e)
            errors.append(f"{await user_name(uid)}: {e}")
            continue
        kicked.append(uid)
        try:
            await bot.send_message(chat, text_fn(mention(uid, await user_name(uid))))
        except Exception:
            pass


async def enforce_team(bot, chat_id):
    """Перед игрой и во время неё (игра в чате chat_id):
    1) из этого чата выгоняем всех, кто состоит в противоположной команде и не записан в список этой команды;
    2) из чата противоположной команды выгоняем всех, кто записан в список этой команды или закреплён за ней —
       участник сидит только в чате своей (или играющей) команды.
    Возвращает (кикнутые, ошибки)."""
    kicked, errors = [], []
    key = config.team_key(chat_id)
    if not key or not await window_active(chat_id):
        return kicked, errors
    other_key = config.other_team(key)
    other = config.TEAMS[other_key]
    here = config.TEAMS[key]
    listed = await team_list_ids(chat_id)
    rows = await db.q(
        "SELECT m.user_id FROM members m WHERE m.chat_id=? AND (m.user_id IN (SELECT user_id FROM bank WHERE home=?) "
        "OR (m.user_id NOT IN (SELECT user_id FROM bank) AND m.user_id IN (SELECT user_id FROM members WHERE chat_id=?)))",
        (chat_id, other_key, other["chat_id"] or 0))
    await _kick_from(
        bot, chat_id, [r["user_id"] for r in rows if r["user_id"] not in listed],
        lambda who: f"🚪 {who} состоит в команде {other['title']} и не записан(а) в список {here['title']} — исключён(а) на время игры.",
        kicked, errors)
    if other["chat_id"]:
        # из чата противоположной команды уходят: записанные в список этой команды и все, кто за ней закреплён
        # (кроме тех, кто записан в список той команды — они играют там)
        homes = {r["user_id"] for r in await db.q("SELECT user_id FROM bank WHERE home=?", (key,))}
        other_listed = await team_list_ids(other["chat_id"])
        there = await db.q("SELECT user_id FROM members WHERE chat_id=?", (other["chat_id"],))
        await _kick_from(
            bot, other["chat_id"],
            [r["user_id"] for r in there if (r["user_id"] in listed or r["user_id"] in homes) and r["user_id"] not in other_listed],
            lambda who: f"🚪 {who} играет за {here['title']} / состоит в ней — исключён(а) из чата {other['title']} на время игры.",
            kicked, errors)
    return kicked, errors


_enforce = {}  # chat -> [задача, нужен ли ещё один проход]


def schedule_enforce(bot, chat_id):
    """Проверка «чужих» перед игрой после записи в список: серия нажатий склеивается в один проход."""
    if not config.team_key(chat_id):
        return
    st = _enforce.get(chat_id)
    if st:
        st[1] = True
        return
    st = _enforce[chat_id] = [None, False]

    async def run():
        try:
            while True:
                st[1] = False
                try:
                    await enforce_team(bot, chat_id)
                except Exception:
                    log.exception("enforce failed")
                if not st[1]:
                    break
                await asyncio.sleep(2)
        finally:
            _enforce.pop(chat_id, None)

    st[0] = asyncio.create_task(run())


async def team_link(bot, target_key):
    """Ссылка-заявка в чат команды target_key (создаётся один раз и запоминается)."""
    target = config.TEAMS[target_key]
    if not target["chat_id"]:
        return None
    meta = f"cc_link_{target['chat_id']}"
    link = await db.get_meta(meta)
    if not link:
        link = (await bot.create_chat_invite_link(target["chat_id"], name="сс", creates_join_request=True)).invite_link
        await db.set_meta(meta, link)
    return link


async def _link_cmd(m, bot, target_key):
    here = config.team_key(m.chat.id)
    if not here:
        return await m.reply("Эта команда работает только в чатах команд.")
    if here == target_key:
        return await m.reply(f"Вы уже в чате {config.TEAMS[here]['title']}. "
                             f"Ссылка на другую команду: <code>{'.стар' if here == 'midnight' else '.мид'}</code>")
    try:
        link = await team_link(bot, target_key)
    except Exception as e:
        return await m.reply(f"❗ Не удалось создать ссылку (бот должен быть админом с правом приглашений): {esc(e)}")
    if not link:
        return await m.reply("Чат этой команды не настроен.")
    await m.reply(f"🔗 {config.TEAMS[target_key]['title']}\nВступление по заявке: {link}\n"
                  "С 20:00 до 21:00 (МСК) вход закрыт — идут Голодные игры, заявку бот примет после 21:00.")


@cmd(".мид")
async def c_mid(m, args, bot):
    """Выдача ссылки на Midnight (пишется в чате Starlight)."""
    await _link_cmd(m, bot, "midnight")


@cmd(".стар")
async def c_star(m, args, bot):
    """Выдача ссылки на Starlight (пишется в чате Midnight)."""
    await _link_cmd(m, bot, "starlight")


async def on_join_request(req, bot):
    key = config.team_key(req.chat.id)
    if not key:
        return
    if await blacklist.block_join(bot, key, req.from_user.id, getattr(req, "user_chat_id", None) or req.from_user.id):
        return  # человек в ЧС этой команды — заявка отклонена, ему написано в личку
    # трогаем только заявки по ссылке, созданной самим ботом (.мид / .стар); чужие ссылки не обрабатываем
    inv = getattr(req, "invite_link", None)
    creator = getattr(inv, "creator", None)
    if not inv or not creator or creator.id != bot.id:
        return
    other = config.TEAMS[config.other_team(key)]["chat_id"]
    uid = req.from_user.id
    dm = getattr(req, "user_chat_id", None) or uid
    if uid in config.OWNER_IDS or uid in config.GROUP_OWNER_IDS:
        try:
            await bot.approve_chat_join_request(req.chat.id, uid)
        except Exception as e:
            log.warning("approve owner failed: %s", e)
        return
    await db.touch_user(uid, req.from_user.full_name, req.from_user.username)
    if other and uid in await team_list_ids(other) and await window_active(other):
        try:
            await bot.decline_chat_join_request(req.chat.id, uid)
            await bot.send_message(dm, "Вы записаны в список другой команды на ближайшую игру — вступить сюда сейчас нельзя.")
        except Exception:
            pass
        return
    if await window_active(req.chat.id) and uid not in await team_list_ids(req.chat.id) and await belongs_to_other(req.chat.id, uid):
        try:
            await bot.decline_chat_join_request(req.chat.id, uid)
            await bot.send_message(dm, "Вы состоите в другой команде и не записаны в список этой — вступить сюда перед игрой нельзя.")
        except Exception:
            pass
        return
    # Автопринятие — только по ссылке бота, иначе заявку рассматривают админы.
    if await db.get_setting(req.chat.id, "auto_approve", "1") != "1":
        return
    if join_closed():  # идут Голодные игры: заявка ждёт до 21:00
        await db.x("INSERT INTO join_queue(chat_id,user_id,ts) VALUES(?,?,?) "
                   "ON CONFLICT(chat_id,user_id) DO UPDATE SET ts=excluded.ts", (req.chat.id, uid, time.time()))
        try:
            await bot.send_message(dm, "Сейчас идут Голодные игры (20:00–21:00 МСК), вход закрыт. "
                                       "Заявка сохранена — после 21:00 бот примет вас автоматически.")
        except Exception:
            pass
        return
    try:
        await bot.approve_chat_join_request(req.chat.id, uid)
    except Exception as e:
        log.warning("approve failed: %s", e)


async def flush_join_queue(bot):
    """После 21:00 принимает заявки, пришедшие во время закрытого входа."""
    for r in await db.q("SELECT chat_id,user_id FROM join_queue"):
        await db.x("DELETE FROM join_queue WHERE chat_id=? AND user_id=?", (r["chat_id"], r["user_id"]))
        key = config.team_key(r["chat_id"])
        if key and await blacklist.is_blacklisted(key, r["user_id"]):  # попал в ЧС, пока ждал
            try:
                await bot.decline_chat_join_request(r["chat_id"], r["user_id"])
            except Exception:
                pass
            continue
        if await window_active(r["chat_id"]) and r["user_id"] not in await team_list_ids(r["chat_id"]) \
                and await belongs_to_other(r["chat_id"], r["user_id"]):
            try:
                await bot.decline_chat_join_request(r["chat_id"], r["user_id"])
            except Exception:
                pass
            continue
        try:
            await bot.approve_chat_join_request(r["chat_id"], r["user_id"])
        except Exception as e:  # заявка могла быть отозвана или принята админом
            log.info("queued approve failed %s: %s", r["user_id"], e)
        await asyncio.sleep(0.3)


async def sync_members(bot):
    """Собирает участников чатов команд в базу: админы — через Bot API, все — через Telethon (если подключён).
    Ушедших из чата убирает. Возвращает отчёт {команда: {"admins": n, "all": n|None, "error": текст}}."""
    import mtproto
    report = {}
    for key, t in config.TEAMS.items():
        cid = t["chat_id"]
        if not cid:
            continue
        rep = {"admins": 0, "all": None, "error": ""}
        try:
            for a in await bot.get_chat_administrators(cid):
                if not a.user.is_bot:
                    await db.touch_user(a.user.id, a.user.full_name, a.user.username)
                    await db.add_member(cid, a.user.id)
                    rep["admins"] += 1
        except Exception as e:
            log.warning("admins sync failed %s: %s", cid, e)
            rep["error"] = f"админы: {e}"
        if mtproto.available():
            link = None
            try:
                link = await team_link(bot, key)
            except Exception as e:
                log.warning("invite link failed %s: %s", cid, e)
            n, err = await mtproto.sync_chat(cid, link)
            rep["all"] = n
            if err:
                rep["error"] = (rep["error"] + "; " if rep["error"] else "") + err
        else:
            rep["error"] = (rep["error"] + "; " if rep["error"] else "") + "MTProto выключен (API_ID/API_HASH/telethon) — видны только админы"
        report[key] = rep
    return report


def _report_text(report, title):
    lines = [title]
    bad = False
    for key, r in report.items():
        cnt = r["all"] if r["all"] is not None else r["admins"]
        lines.append(f"• {config.TEAMS[key]['title']}: {cnt} уч." + (f" ⚠️ {r['error']}" if r["error"] else ""))
        bad |= bool(r["error"]) or not cnt
    return "\n".join(lines), bad


async def notify_owners(bot, text):
    for uid in config.OWNER_IDS:
        try:
            await bot.send_message(uid, text, parse_mode=None)
        except Exception:
            pass


async def startup_sync(bot):
    known_chats = {row["chat_id"]: "" for row in await db.q("SELECT DISTINCT chat_id FROM members")}
    for team in config.TEAMS.values():
        if team["chat_id"]:
            known_chats[team["chat_id"]] = team["title"]
    for chat_id, title in known_chats.items():
        try:
            member = await bot.get_chat_member(chat_id, bot.id)
        except Exception:
            log.exception("could not check configured group %s during startup", chat_id)
            continue
        if member.status in ("left", "kicked"):
            continue
        await db.x("INSERT INTO managed_chats(chat_id,title) VALUES(?,?) "
                   "ON CONFLICT(chat_id) DO UPDATE SET title=CASE WHEN excluded.title<>'' "
                   "THEN excluded.title ELSE managed_chats.title END", (chat_id, title))
        row = await db.one("SELECT added_by FROM managed_chats WHERE chat_id=?", (chat_id,))
        actor = None
        if row and row["added_by"]:
            actor = SimpleNamespace(id=row["added_by"], full_name=await user_name(row["added_by"]))
        await check_group_health(bot, chat_id, actor)
    report = await sync_members(bot)
    text, bad = _report_text(report, "🔄 Синхронизация при запуске")
    if bad:  # при запуске пишем только о проблемах
        await notify_owners(bot, text)
    try:  # общий список баллов должен висеть в канале сразу после запуска
        from economy import refresh_channel
        await refresh_channel(bot)
    except Exception:
        log.exception("startup refresh failed")


async def _is_present(bot, chat, uid):
    """True/False — состоит ли человек в чате; None — не удалось выяснить (тогда ничего не трогаем)."""
    try:
        mem = await bot.get_chat_member(chat, uid)
    except Exception:
        return None
    if mem.user and not mem.user.is_bot:  # заодно подтягиваем актуальный ник — подпись в списке обновится в течение суток
        await db.touch_user(uid, mem.user.full_name, mem.user.username)
    if mem.status in ("left", "kicked"):
        return False
    if mem.status == "restricted" and not getattr(mem, "is_member", True):
        return False
    return True


async def daily_check(bot):
    """Каждый день в 00:00 МСК: собираем участников чатов команд, убираем из списка баллов тех, кто больше
    не состоит ни в одной команде, и добавляем новых. Создатель/овнеры и владельцы чатов не синхронизируются
    (из списка не убираются). Итог приходит создателю в личку."""
    from economy import refresh_channel
    report = await sync_members(bot)
    chats = [(key, t["chat_id"]) for key, t in config.TEAMS.items() if t["chat_id"]]
    protected = set(config.OWNER_IDS) | set(config.GROUP_OWNER_IDS)
    for _, cid in chats:
        try:
            protected |= {a.user.id for a in await bot.get_chat_administrators(cid) if a.status == "creator"}
        except Exception:
            pass
    removed, added = [], []
    for r in await db.q("SELECT user_id FROM bank"):
        uid = r["user_id"]
        if uid in protected or not chats:
            continue
        states = []
        for _, cid in chats:
            states.append(await _is_present(bot, cid, uid))
            await asyncio.sleep(0.05)
        if all(st is False for st in states):  # ушёл из всех команд (ошибки проверки не считаются)
            await db.x("DELETE FROM bank WHERE user_id=?", (uid,))
            removed.append(uid)
    for key, cid in chats:
        for r in await db.q("SELECT user_id FROM members WHERE chat_id=? AND user_id NOT IN (SELECT user_id FROM bank)", (cid,)):
            if r["user_id"] == bot.id:
                continue
            await db.x("INSERT INTO bank(user_id,home,value,absent) VALUES(?,?,0,0) ON CONFLICT DO NOTHING", (r["user_id"], key))
            added.append(r["user_id"])
    await refresh_channel(bot)
    text = _report_text(report, "🔄 Ежедневная синхронизация (00:00 МСК)")[0]
    text += f"\nСписок баллов: убрано {len(removed)}, добавлено {len(added)}."
    await notify_owners(bot, text)


async def on_chat_member(upd, bot):
    """Вход/выход участника: обновляем базу, списки игр и список баллов в канале."""
    key = config.team_key(upd.chat.id)
    user = upd.new_chat_member.user
    uid = user.id
    st = upd.new_chat_member.status
    if is_bot_owner(uid) and st == "kicked":
        try:
            await bot.unban_chat_member(upd.chat.id, uid, only_if_banned=True)
            tag = f"@{user.username}" if user.username else mention(uid, user.full_name)
            await bot.send_message(upd.chat.id, f"⚠️ Владельца бота {tag} нельзя банить.")
        except Exception:
            log.exception("could not restore bot owner %s in chat %s", uid, upd.chat.id)
    is_present_owner = st in ("member", "administrator", "creator") or (
        st == "restricted" and getattr(upd.new_chat_member, "is_member", False)
    )
    if uid in config.OWNER_IDS and is_present_owner:
        await check_group_health(bot, upd.chat.id, upd.from_user)
    if st in ("member", "administrator", "creator", "restricted"):
        await db.touch_user(uid, user.full_name, user.username)
        await db.add_member(upd.chat.id, uid)
        if key:
            await db.x("UPDATE bank SET absent=0 WHERE user_id=? AND home=?", (uid, key))
    elif st in ("left", "kicked"):
        await db.remove_member(upd.chat.id, uid)
        if key:
            await db.x("UPDATE bank SET absent=1 WHERE user_id=? AND home=?", (uid, key))
            from lists import remove_from_lists
            await remove_from_lists(bot, upd.chat.id, uid)
    if key:
        from economy import schedule_refresh
        schedule_refresh(bot)


async def scheduler(bot):
    last_health_check = 0
    while True:
        try:
            if time.monotonic() - last_health_check >= HEALTH_CHECK_INTERVAL:
                await check_managed_chats(bot)
                last_health_check = time.monotonic()
            for t in config.TEAMS.values():
                if t["chat_id"]:
                    schedule_enforce(bot, t["chat_id"])
            await run_auto_polls(bot)
            from lists import expire_rosters
            await expire_rosters(bot)
            await blacklist.process_week(bot)
            if not join_closed():
                await flush_join_queue(bot)
            await db.x("DELETE FROM warns WHERE until IS NOT NULL AND until<?", (time.time(),))
            await db.x("DELETE FROM done_lists WHERE until<?", (time.time(),))
            today = now().strftime("%Y-%m-%d")
            if now().hour >= config.DAILY_CHECK_HOUR and await db.get_meta("last_daily") != today:
                await db.set_meta("last_daily", today)
                asyncio.create_task(daily_check(bot))  # долгая сверка не должна задерживать остальные проверки
        except Exception:
            log.exception("scheduler error")
        await asyncio.sleep(60)
