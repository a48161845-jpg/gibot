"""Списки записи на игры: обычные ({user}/{cap}) и тематические (места по никам персонажей). Тип бот определяет сам."""
import asyncio
import html
import json
import logging
import re
import time
import unicodedata
from datetime import datetime, timedelta

from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto

import config
import db
from core import cb, cmd, esc, has_perm, mention
from games import FMT, now, upcoming

log = logging.getLogger("lists")
PH = "———"
CAPMARK = "⁣"  # невидимая метка: эта строка — место капитана
KEYCAP = re.compile(r"((?:[0-9]️?⃣)+)")
TAG = re.compile(r"<[^>]+>")
PLACE = re.compile(r"@[A-Za-z0-9_]{2,}|[—–\-]{2,}|—")
_DASHES = re.compile(r"[—–]|-{2,}")
_locks = {}


def plain(s):
    return TAG.sub("", s)


def is_cap(line):
    if CAPMARK in line:
        return True
    t = unicodedata.normalize("NFKC", plain(line)).lower()
    return "captain" in t or "капитан" in t


def normalize(tpl):
    """Приводит шаблон к виду, где каждое место = '———'.
    Понимает {cap} (капитан) и {user} (игрок), а также старый формат с 1️⃣ @ник / ———."""
    out = []
    for line in tpl.strip("\n").split("\n"):
        if "{cap}" in line:
            line = line.replace("{cap}", PH, 1).replace("{user}", PH) + CAPMARK
        elif "{user}" in line:
            line = line.replace("{user}", PH)
        elif is_cap(line):
            idx = line.find("➘")
            if idx == -1:
                idx = line.find(":")
            if idx != -1:
                before, after = line[:idx + 1], line[idx + 1:]
                j = after.rfind("⭐")
                tail = after[j:] if j != -1 else ""
                line = before + "  " + PH + "   " + tail
        else:
            m = KEYCAP.search(line)
            if m:
                tail = line[m.end():]
                n = PLACE.search(tail)
                tail = tail[:n.start()] + PH + tail[n.end():] if n else " " + PH + tail
                line = line[:m.end()] + tail
        out.append(line)
    return "\n".join(out)


# ---------- тематические списки ----------
# Места — ники из шаблона: «St | Мэйвис», «Mn | Jacob Portman», строка кэпа «CAP : @ник» (кэп — такое же место, без 👑).
# Ищутся по приставкам (THEME_PREFIXES), по значению после «CAP :», по пометке @ перед ником или по [скобкам].
# Шаблон копируется как есть, с форматированием. При наборе бот ничего не разбирает: по 👍 берёт
# имя/юзернейм нажавшего и ставит его на место, чей ник в них содержится, ссылкой на профиль.
THEME_PREFIXES = ("St", "Mn")
_AT_RE = re.compile(r"@(?P<name>\w[\w .'’\-|]*)")
_AUTO_RE = re.compile(r"(?<![^\W\d_])(?P<name>(?:" + "|".join(THEME_PREFIXES) + r")\s*\|\s*\w[\w .'’\-]*)", re.I)
_CAPVAL = re.compile(r"\s*(?P<name>@?\w[\w .'’\-|]*)")
_TAILPFX = re.compile(r"(?:" + "|".join(THEME_PREFIXES) + r")\s*\|(.*)$", re.I)
_TAGRE = re.compile(r"<[^>]*>")
_USERLINK = re.compile(r'<a href="(?:tg://user\?id=\d+|https?://t\.me/[^"]+)">(.*?)</a>', re.S)
_CODETAG = re.compile(r"<(/?)(code|pre)(\s[^>]*)?>")
_CODESTRIP = re.compile(r"</?(?:code|pre)(?:\s[^>]*)?>")
_CAPWORDS = ("cap", "кэп", "кап", "captain", "капитан")
CAPTION_MAX = 1024
# сердечко рядом с ником (после него) — часть места: при вставке заменяется именем нажавшего, второго сердечка не будет
_HEARTS = "❤♥🤍🖤🤎💙💚💛🧡💜💗💖💕💞💓💘💝💟❣🩷🩵🩶💔"
_HEART_TAIL = re.compile(r"(?:\s*[" + _HEARTS + r"]\ufe0f?)+")
_BRACKET_RE = re.compile(r"\[(?P<inner>[^\[\]\n]{2,60})\]")  # явная пометка места: [St | Мэйвис 🤍]
_STOP = {"the", "miss", "mr", "mrs", "ms", "мисс", "мистер", "миссис", "of"}


def _norm(s):
    s = unicodedata.normalize("NFKC", s or "").casefold().replace("ё", "е")
    return "".join(ch for ch in s if ch.isalnum())


def _slot_key(label):
    return _norm(html.unescape(_TAGRE.sub("", label)).split("|")[-1])


def _visible(line):
    """Видимый текст строки без тегов, приведённый NFKC (𝐒𝐭 -> St), и карта: позиция -> индекс в исходной строке."""
    chars, idx, pos = [], [], 0
    for m in list(_TAGRE.finditer(line)) + [None]:
        end = m.start() if m else len(line)
        for i in range(pos, end):
            for ch in unicodedata.normalize("NFKC", line[i]):
                chars.append(ch)
                idx.append(i)
        if m:
            pos = m.end()
    return "".join(chars), idx


def _balance_code(lines):
    """Моно (<code>/<pre>), растянутое на несколько строк, делим по строкам: каждая строка парная сама по себе."""
    stack, out = [], []
    for ln in lines:
        pre = "".join(stack)
        for m in _CODETAG.finditer(ln):
            if m.group(1):
                for k in range(len(stack) - 1, -1, -1):
                    if stack[k].startswith("<" + m.group(2)):
                        del stack[k]
                        break
            else:
                stack.append(m.group(0))
        out.append(pre + ln + "".join("</" + re.match(r"<(\w+)", t).group(1) + ">" for t in reversed(stack)))
    return out


def _ext_heart(vis, b):
    """Конец места с учётом сердечек, стоящих сразу после ника."""
    m = _HEART_TAIL.match(vis, b)
    return m.end() if m else b


def parse_themed(body):
    """Шаблон -> (template с ⟦n⟧ на месте каждого ника (вместе с сердечком рядом), [{label,key}])."""
    body = _USERLINK.sub(r"\1", body.strip("\n"))  # готовое сообщение со ссылками-упоминаниями -> обычный текст
    out, slots = [], []
    for line in _balance_code(body.split("\n")):
        vis, idx = _visible(line)
        found = []  # (начало в строке, конец в строке, начало в vis, конец в vis)

        def add(o_a, o_b, v1, v2):
            found.append((idx[o_a], idx[o_b - 1] + 1, v1, v2))

        cut = next((i for i, ch in enumerate(vis) if ch in ":➘"), -1)
        if cut != -1 and _norm(vis[:cut]) in _CAPWORDS:  # «CAP :», «C A P :», «Кэп ➘» — значение после двоеточия это место
            m = _CAPVAL.match(vis, cut + 1)
            if m:
                name = m.group("name").rstrip(" -|")
                a, b = m.start("name"), m.start("name") + len(name)
                if _slot_key(name):
                    e = _ext_heart(vis, b)
                    add(a, e, a, e)
        else:
            for m in _BRACKET_RE.finditer(vis):  # 1) [ник] — явная пометка, скобки уходят вместе с местом
                if _slot_key(re.sub("[" + _HEARTS + "\ufe0f]", "", m.group("inner"))):
                    add(m.start(), m.end(), m.start() + 1, m.end() - 1)
            if not found:
                for rx in (_AUTO_RE, _AT_RE):  # 2) «St | Имя», 3) если таких нет в строке — места с @
                    for m in rx.finditer(vis):
                        name = m.group("name").rstrip(" -|")
                        a = m.start("name") if rx is _AUTO_RE else m.start()
                        b = m.start("name") + len(name)
                        if _slot_key(name):
                            e = _ext_heart(vis, b)
                            add(a, e, a if rx is _AUTO_RE else a + 1, e)
                    if found:
                        break
        # подпись места берём из ОРИГИНАЛЬНОЙ строки (шрифт приставки 𝑀𝑛 / 𝐒𝐭 и ника сохраняется), NFKC нужен только для поиска
        labels = [(_TAGRE.sub("", line[idx[v1]:idx[v2 - 1] + 1]) if v2 > v1 else _TAGRE.sub("", vis[v1:v2])).strip()
                  for _, _, v1, v2 in found]
        base = len(slots)
        for k in reversed(range(len(found))):
            o1, o2, v1, v2 = found[k]
            inner = line[o1:o2]
            # место помечаем его номером ⟦n⟧; теги, попавшие внутрь, возвращаем следом — разметка остаётся парной
            line = line[:o1] + f"⟦{base + k}⟧" + "".join(_TAGRE.findall(inner)) + line[o2:]
        line = re.sub(r"<(b|i|u|s|em|strong|code)></\1>|<tg-emoji[^>]*></tg-emoji>", "", line)  # пустые пары после вырезания
        slots.extend({"label": lb, "key": _slot_key(re.sub("[" + _HEARTS + "\ufe0f]", "", lb))} for lb in labels)
        out.append(line)
    return "\n".join(out), slots


def _words(s):
    s = unicodedata.normalize("NFKC", s or "").casefold().replace("ё", "е")
    return [w for w in re.findall(r"[^\W_]+", s) if len(w) >= 3 and w not in _STOP]


def find_slot(slots, taken, full_name, username=""):
    """Место для нажавшего (имя и фамилия считаются, порядок слов не важен).
    1) ник места целиком есть в имени/юзернейме — самое длинное совпадение;
    2) иначе по словам: имя или фамилия места есть среди слов в имени нажавшего — побеждает место с наибольшим числом
       совпавших слов, если оно одно (или одно свободное);
    3) иначе хвост после «St |» / «Mn |» входит ровно в одно место."""
    n = _norm(full_name) + "|" + _norm(username)
    hits = [i for i, s in enumerate(slots) if s["key"] and s["key"] in n]
    if hits:
        top = max(len(slots[i]["key"]) for i in hits)
        hits = [i for i in hits if len(slots[i]["key"]) == top]
        return next((i for i in hits if i not in taken), hits[0])
    uw = set(_words(full_name) + _words(username))
    score = {i: sum(1 for w in set(_words(s["label"].split("|")[-1])) if w in uw) for i, s in enumerate(slots)}
    score = {i: v for i, v in score.items() if v}
    if score:
        top = max(score.values())
        best = [i for i, v in score.items() if v == top]
        if len(best) == 1:
            return best[0]
        free = [i for i in best if i not in taken]
        if len(free) == 1:
            return free[0]
        return None
    m = _TAILPFX.search(unicodedata.normalize("NFKC", full_name or ""))
    tail = _norm(m.group(1)) if m else ""
    if len(tail) >= 3:
        c = [i for i, s in enumerate(slots) if s["key"] and tail in s["key"]]
        if len(c) == 1:
            return c[0]
        free = [i for i in c if i not in taken]
        if len(free) == 1:
            return free[0]
    return None


def link_label(p):
    """Нажавший встаёт на место ссылкой на профиль: есть @юзернейм — t.me/ник, нет — tg://user?id. Текст ссылки — его имя."""
    name = p["name"] if len(p["name"]) <= 40 else p["name"][:39] + "…"
    if p.get("username"):
        return f'<a href="https://t.me/{p["username"]}">{esc(name)}</a>'
    return mention(p["id"], name)


_MARK = re.compile(r"⟦(\d+)⟧")


def render_themed(tpl, slots, state):
    by_slot = {p.get("slot"): p for p in state.get("players", [])}
    out = []
    for line in tpl.split("\n"):
        ids = [int(i) for i in _MARK.findall(line)]
        if ids:
            if any(by_slot.get(i) for i in ids):
                line = _CODESTRIP.sub("", line)  # на занятом месте моно убираем — ссылка в нём не кликается

            def put(m):
                i = int(m.group(1))
                if by_slot.get(i):
                    return link_label(by_slot[i])
                return slots[i]["label"] if i < len(slots) else ""
            line = _MARK.sub(put, line)
        out.append(line)
    return "\n".join(out)


def count_slots(tpl):
    return sum(l.count(PH) for l in tpl.split("\n") if PH in l and not is_cap(l))


def has_cap(tpl):
    return any(is_cap(l) and PH in l for l in tpl.split("\n"))


def label(u, mode):
    if mode == "username" and u.get("username"):
        return "@" + u["username"]
    name = u["name"] if len(u["name"]) <= 40 else u["name"][:39] + "…"
    return mention(u["id"], name)


def render(tpl, state, mode):
    """Игроки заполняют места по порядку."""
    players = state.get("players", [])
    cap = state.get("captain")
    out, si = [], 0
    for line in tpl.split("\n"):
        if PH in line:
            if is_cap(line):
                line = line.replace(PH, label(cap, mode) if cap else PH, 1)
            else:
                parts = line.split(PH)
                line = parts[0]
                for tail in parts[1:]:
                    line += (label(players[si], mode) if si < len(players) else PH) + tail
                    si += 1
        out.append(line)
    return "\n".join(out)


def full_text(row, state):
    if row["kind"] == "themed":
        return render_themed(row["template"], json.loads(row["slots"] or "[]"), state)
    return render(row["template"], state, row["mode"])


def is_full(row, state):
    if row["kind"] == "themed":
        n = len(json.loads(row["slots"] or "[]"))
        return n > 0 and len(state["players"]) >= n
    slots = count_slots(row["template"])
    cap_ok = state.get("captain") is not None or not has_cap(row["template"])
    return slots > 0 and len(state["players"]) >= slots and cap_ok


def list_kb(num, themed=False):
    btns = [InlineKeyboardButton(text="👍", callback_data=f"ls:like:{num}"),
            InlineKeyboardButton(text="👎", callback_data=f"ls:dis:{num}")]
    if not themed:  # в тематических списках кэп — обычное место, короны нет
        btns.append(InlineKeyboardButton(text="👑", callback_data=f"ls:cap:{num}"))
    return InlineKeyboardMarkup(inline_keyboard=[btns])


def setup_kb(num, mode):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=("✅ " if mode == "name" else "") + "Имя (ID)", callback_data=f"ls:mn:{num}"),
         InlineKeyboardButton(text=("✅ " if mode == "username" else "") + "@Username", callback_data=f"ls:mu:{num}")],
        [InlineKeyboardButton(text="🆕 Сброс и запуск", callback_data=f"ls:go:{num}")],
    ])


def empty_state():
    return json.dumps({"captain": None, "players": []})


# ---------- определение типа шаблона ----------
def detect(body):
    """Сам понимает, какой это список: -> ("normal", шаблон, None) | ("themed", шаблон, места) | None.

    1) есть {user}/{cap} — обычный; 2) пустые места «———» в нумерованных строках — обычный;
    3) ники «St | Имя» / «Mn | Имя» или [St | Имя] — тематический; 4) нумерованные строки / «———» рядом с текстом — обычный;
    5) @Имя, [Имя], «CAP : Имя» — тематический; 6) остались только строки-прочерки или строка капитана — обычный."""
    normal = normalize(body)
    ok = count_slots(normal) > 0 or has_cap(normal)
    result = ("normal", normal, None)
    if "{user}" in body or "{cap}" in body:
        return result if ok else None
    vis = [_visible(line)[0] for line in body.split("\n")]
    numbered = [v for v in vis if KEYCAP.search(v)]
    if ok and any(_DASHES.search(v[KEYCAP.search(v).end():]) for v in numbered):
        return result
    strong = any(_AUTO_RE.search(v) or any("|" in b.group("inner") for b in _BRACKET_RE.finditer(v)) for v in vis)
    if not strong and ok and (numbered or any(_DASHES.search(v) and _norm(v) for v in vis)):
        return result
    tpl, slots = parse_themed(body)
    if slots:
        return "themed", tpl, slots
    return result if ok else None


def _has_prefix(name, prefix):
    a = re.sub(r"\s+", "", name or "").lower()
    b = re.sub(r"\s+", "", prefix or "").lower()
    return a.startswith(b)


def _photo_id(msg):
    if msg is not None and msg.photo:
        return msg.photo[-1].file_id
    return None


HOWTO = ("Формат: <code>+список 1</code> и шаблон с новой строки (или ответом на сообщение с шаблоном). "
         "Можно с картинкой — бот её запомнит.\n"
         "Бот сам поймёт тип:\n• обычный — места <code>{user}</code> и <code>{cap}</code>\n"
         "• тематический — ники <code>St | Мэйвис</code> / <code>Mn | Jacob Portman</code>, "
         "<code>@Имя</code> или <code>CAP : ник</code>")


@cmd("+список", perm="lists")
async def c_create(m, args, bot):
    mt = re.match(r"\s*(\d{1,4})(?!\d)", args or "")
    if not mt:
        return await m.reply(HOWTO)
    num = int(mt.group(1))
    full = m.html_text or ""
    body = full.split("\n", 1)[1] if "\n" in full else ""
    if not body.strip() and m.reply_to_message:
        body = m.reply_to_message.html_text or ""
    if not body.strip():
        return await m.reply("Нет шаблона: напишите его со следующей строки или ответьте на сообщение с ним.")
    found = detect(body)
    if not found:
        return await m.reply("Не нашёл мест в шаблоне.\n\n" + HOWTO)
    kind, tpl, slots = found
    photo = _photo_id(m) or _photo_id(m.reply_to_message)
    await db.x(
        "INSERT INTO lists(chat_id,num,template,state,msg_id,mode,photo,kind,slots) VALUES(?,?,?,?,NULL,'name',?,?,?) "
        "ON CONFLICT(chat_id,num) DO UPDATE SET template=excluded.template,state=excluded.state,msg_id=NULL,roster_until=NULL,"
        "photo=COALESCE(excluded.photo, lists.photo), kind=excluded.kind, slots=excluded.slots",
        (m.chat.id, num, tpl, empty_state(), photo, kind,
         json.dumps(slots, ensure_ascii=False) if slots else None))
    row = await db.one("SELECT photo FROM lists WHERE chat_id=? AND num=?", (m.chat.id, num))
    pic = ", 🖼 картинка сохранена" if row and row["photo"] else ""
    if kind == "themed":
        names = ", ".join(esc(s["label"]) for s in slots)
        text = f"✅ Тематический список №{num} добавлен (мест: {len(slots)}{pic}).\nНики-места: {names}"
    else:
        text = f"✅ Список №{num} добавлен (мест: {count_slots(tpl)}, кэп: {'да' if has_cap(tpl) else 'нет'}{pic})."
    await m.reply(text[:3900] + f"\nВызвать: <code>.список {num}</code>")


@cmd(".список", perm="lists")
async def c_call(m, args, bot):
    mt = re.match(r"\s*(\d{1,4})(?!\d)", args or "")
    if not mt:
        return await c_all(m, "", bot)
    num = int(mt.group(1))
    row = await db.one("SELECT mode FROM lists WHERE chat_id=? AND num=?", (m.chat.id, num))
    if not row:
        return await m.reply("Такого списка нет.")
    await db.x("UPDATE lists SET state=?, roster_until=NULL WHERE chat_id=? AND num=?", (empty_state(), m.chat.id, num))
    await m.answer(f"Настройка списка №{num} (список очищен):", reply_markup=setup_kb(num, row["mode"]))


@cmd("-список", perm="lists")
async def c_delete(m, args, bot):
    mt = re.match(r"\s*(\d{1,4})(?!\d)", args or "")
    if not mt:
        return await m.reply("Формат: <code>-список 1</code>")
    if not await db.x("DELETE FROM lists WHERE chat_id=? AND num=?", (m.chat.id, int(mt.group(1)))):
        return await m.reply("Такого списка нет.")
    await m.reply("🗑 Список удалён.")


@cmd(".убрать", ".изсписка", perm="lists")
async def c_kick(m, args, bot):
    """Убрать человека из списка (ответом / @ником / ID), даже если список уже набран."""
    from core import resolve_target, user_link
    uid, rest = await resolve_target(m, args)
    w = rest.split()
    num = int(w[0]) if w and w[0].isdigit() else None
    if uid is None:
        return await m.reply("Формат: <code>.убрать @username</code> или ответом на сообщение человека. "
                             "Можно с номером списка: <code>.убрать @username 2</code>")
    done = await kick_from_lists(bot, m.chat.id, uid, num)
    if not done:
        return await m.reply("Этого человека нет в списках" + (f" №{num}." if num else "."))
    who = await user_link(uid)
    lines = [f"✅ {who} убран из списка №{n}" + (" — список снова открыт для записи" if reopened else "") for n, reopened in done]
    await m.reply("\n".join(lines))


# ---------- предпросмотр списков ----------
MENU_TEXT = "📋 <b>Списки чата</b>\nНажмите номер — покажу этот список. 🖼 — с картинкой, 🎭 — тематический."
_PROFILE_LINK = re.compile(r'<a href="(?:tg://user\?id=\d+|https://t\.me/\w+)">(.*?)</a>', re.S)


async def _menu_kb(chat, current=None):
    rows = await db.q("SELECT num, kind, photo IS NOT NULL AS pic FROM lists WHERE chat_id=? ORDER BY num", (chat,))
    if not rows:
        return None
    btns = []
    for r in rows[:90]:  # лимит Telegram на число кнопок
        mark = ("🖼" if r["pic"] else "") + ("🎭" if r["kind"] == "themed" else "")
        text = f"{r['num']}{mark}"
        btns.append(InlineKeyboardButton(text=f"· {text} ·" if r["num"] == current else text,
                                         callback_data=f"ls:pv:{r['num']}"))
    kb = [btns[i:i + 5] for i in range(0, len(btns), 5)]
    if current is not None:
        kb.append([InlineKeyboardButton(text="⬅️ К перечню", callback_data="ls:menu:0")])
    return InlineKeyboardMarkup(inline_keyboard=kb)


@cmd(".списки", ".лсписок", perm="lists")
async def c_all(m, args, bot):
    kb = await _menu_kb(m.chat.id)
    if not kb:
        return await m.reply("Списков пока нет. Добавить: <code>+список 1</code> и шаблон.")
    await m.reply(MENU_TEXT, reply_markup=kb)


def _caption_len(text):
    return len(html.unescape(plain(text)).encode("utf-16-le")) // 2


async def _replace(call, text, kb, photo=None):
    """Заменяет сообщение предпросмотра. Текст ↔ картинка в Telegram правкой не меняются — тогда отправляем заново."""
    msg = call.message
    try:
        if photo and msg.photo:
            await msg.edit_media(InputMediaPhoto(media=photo, caption=text, parse_mode="HTML"), reply_markup=kb)
        elif not photo and not msg.photo:
            await msg.edit_text(text, reply_markup=kb)
        else:
            if photo:
                await msg.answer_photo(photo, caption=text, reply_markup=kb)
            else:
                await msg.answer(text, reply_markup=kb)
            try:
                await msg.delete()
            except TelegramBadRequest:
                pass
    except TelegramBadRequest as e:
        if "not modified" not in str(e):
            raise


async def _preview(call, action, num):
    chat = call.message.chat.id
    if not await has_perm(chat, call.from_user.id, "lists"):
        return await call.answer("Нет прав", show_alert=True)
    row = None
    if action == "pv":
        row = await db.one("SELECT * FROM lists WHERE chat_id=? AND num=?", (chat, num))
        if not row:
            await call.answer("Этого списка уже нет", show_alert=True)
    if not row:
        kb = await _menu_kb(chat)
        await _replace(call, MENU_TEXT if kb else "Списков пока нет.", kb)
        if action == "menu":
            await call.answer()
        return
    await call.answer()
    # имена без ссылок: предпросмотр никого не тегает
    text = _PROFILE_LINK.sub(r"\1", full_text(row, json.loads(row["state"])))
    photo = row["photo"]
    if photo and _caption_len(text) > CAPTION_MAX:
        photo = None
    await _replace(call, text, await _menu_kb(chat, num), photo)


# ---------- перерисовка запущенных списков ----------
_pending = {}  # (chat, msg_id) -> последнее состояние сообщения, которое осталось отправить
_drawers = {}


_AUTO = object()


def redraw(bot, row, state, kb=_AUTO):
    """Обновляет сообщение со списком в фоне. Пока идёт одна правка, остальные нажатия склеиваются в следующую —
    кнопки отвечают сразу, а бот не упирается в лимиты Telegram."""
    key = (row["chat_id"], row["msg_id"])
    if kb is _AUTO:
        kb = None if is_full(row, state) else list_kb(row["num"], row["kind"] == "themed")
    _pending[key] = (full_text(row, state), kb, bool(row["photo"]))
    if key not in _drawers:
        _drawers[key] = asyncio.create_task(_draw(bot, key))


async def _draw(bot, key):
    chat, msg_id = key
    try:
        while key in _pending:
            item = _pending.pop(key)
            text, kb, has_photo = item
            try:
                order = ("caption", "text") if has_photo else ("text", "caption")
                for kind in order:  # длинный список с картинкой уходит двумя сообщениями — тогда правим текст
                    try:
                        if kind == "caption":
                            await bot.edit_message_caption(chat_id=chat, message_id=msg_id, caption=text, reply_markup=kb)
                        else:
                            await bot.edit_message_text(text, chat_id=chat, message_id=msg_id, reply_markup=kb)
                        break
                    except TelegramBadRequest as e:
                        if "not modified" in str(e):
                            break
                        if kind == order[-1]:
                            raise
            except TelegramRetryAfter as e:
                _pending.setdefault(key, item)  # если за время паузы появилось новое состояние — отправим его
                await asyncio.sleep(e.retry_after + 1)
            except Exception:
                log.exception("не удалось обновить список %s", key)
    finally:
        _drawers.pop(key, None)


def _lock(chat, num):
    return _locks.setdefault((chat, num), asyncio.Lock())


async def _roster_expiry(chat):
    n = now()
    since = (n - timedelta(minutes=config.GAME_LENGTH_MIN)).strftime(FMT)
    game = await db.one("SELECT dt FROM games WHERE chat_id=? AND dt>=? ORDER BY dt LIMIT 1", (chat, since))
    if game:
        start = datetime.strptime(game["dt"], FMT)
        remaining = max((start - n).total_seconds(), 0)
        return time.time() + remaining + (config.GAME_LENGTH_MIN + 30) * 60
    return time.time() + 12 * 3600


async def _save_state(chat, num, st, refresh_expiry=False):
    has_players = bool(st.get("players") or st.get("captain"))
    if refresh_expiry:
        until = await _roster_expiry(chat) if has_players else None
        await db.x("UPDATE lists SET state=?, roster_until=? WHERE chat_id=? AND num=?",
                   (json.dumps(st), until, chat, num))
    else:
        await db.x("UPDATE lists SET state=?, roster_until=CASE WHEN ? THEN roster_until ELSE NULL END "
                   "WHERE chat_id=? AND num=?",
                   (json.dumps(st), has_players, chat, num))


def _strip(st, keep):
    """Состояние без людей, для которых keep(человек) == False. Возвращает (новое состояние, сколько убрано)."""
    cap = st.get("captain")
    players = [p for p in st["players"] if keep(p)]
    new_cap = cap if cap and keep(cap) else None
    removed = len(st["players"]) - len(players) + (1 if cap and not new_cap else 0)
    return {"captain": new_cap, "players": players}, removed


async def _drop_players(bot, chat, keep, themed=True, nums=None):
    """Убирает из запущенных списков всех, для кого keep(человек) == False. Возвращает номера затронутых списков."""
    touched = []
    for r in await db.q("SELECT num FROM lists WHERE chat_id=? AND msg_id IS NOT NULL", (chat,)):
        if nums and r["num"] not in nums:
            continue
        async with _lock(chat, r["num"]):
            row = await db.one("SELECT * FROM lists WHERE chat_id=? AND num=?", (chat, r["num"]))
            if not row or not row["msg_id"] or (not themed and row["kind"] == "themed"):
                continue
            st, n = _strip(json.loads(row["state"]), keep)
            if not n:
                continue
            touched.append(row["num"])
            await _save_state(chat, row["num"], st)
            redraw(bot, row, st)
    return touched


async def remove_from_lists(bot, chat, uid):
    """Человек вышел из чата — убираем его из списков игр (сообщения уже набранных списков не трогаем)."""
    await _drop_players(bot, chat, lambda p: p["id"] != uid)
    for r in await db.q("SELECT num, ids, state FROM done_lists WHERE chat_id=?", (chat,)):
        ids = json.loads(r["ids"])
        if uid in ids:
            st = json.loads(r["state"]) if r["state"] else None
            st = _strip(st, lambda p: p["id"] != uid)[0] if st else None
            await db.x("UPDATE done_lists SET ids=?, state=? WHERE chat_id=? AND num=?",
                       (json.dumps([i for i in ids if i != uid]), json.dumps(st) if st else None, chat, r["num"]))


async def kick_from_lists(bot, chat, uid, num=None):
    """Кэп убирает человека из списков — и из идущих, и из уже набранных (набранный после этого снова открывается
    для записи). Возвращает [(номер списка, True если список снова открыт)]."""
    nums = {num} if num else None
    result = [(n, False) for n in await _drop_players(bot, chat, lambda p: p["id"] != uid, nums=nums)]
    for r in await db.q("SELECT num FROM done_lists WHERE chat_id=?", (chat,)):
        if nums and r["num"] not in nums:
            continue
        async with _lock(chat, r["num"]):
            done = await db.one("SELECT * FROM done_lists WHERE chat_id=? AND num=?", (chat, r["num"]))
            if not done or uid not in json.loads(done["ids"]):
                continue
            ids = [i for i in json.loads(done["ids"]) if i != uid]
            row = await db.one("SELECT * FROM lists WHERE chat_id=? AND num=?", (chat, r["num"]))
            if not (row and done["state"] and done["msg_id"]):  # снимка нет (набран в прошлой версии) — правим только учёт
                await db.x("UPDATE done_lists SET ids=? WHERE chat_id=? AND num=?", (json.dumps(ids), chat, r["num"]))
                result.append((r["num"], False))
                continue
            st, _ = _strip(json.loads(done["state"]), lambda p: p["id"] != uid)
            old = dict(row, msg_id=done["msg_id"])
            if row["msg_id"] is None:  # новый набор не запущен — открываем этот же список снова
                await db.x("UPDATE lists SET state=?, msg_id=? WHERE chat_id=? AND num=?",
                           (json.dumps(st), done["msg_id"], chat, r["num"]))
                await db.x("DELETE FROM done_lists WHERE chat_id=? AND num=?", (chat, r["num"]))
                redraw(bot, old, st, kb=list_kb(r["num"], row["kind"] == "themed"))
                result.append((r["num"], True))
            else:  # уже идёт новый набор — правим только текст старого сообщения
                await db.x("UPDATE done_lists SET ids=?, state=? WHERE chat_id=? AND num=?",
                           (json.dumps(ids), json.dumps(st), chat, r["num"]))
                redraw(bot, old, st, kb=None)
                result.append((r["num"], False))
    return result


async def enforce_prefix(bot, chat):
    """Применяет приставку чата к уже запущенным обычным спискам. Возвращает число убранных людей."""
    prefix = (await db.get_setting(chat, "prefix", "")).strip()
    if not prefix:
        return 0
    return await _drop_players(bot, chat, lambda p: p["id"] in config.GROUP_OWNER_IDS or _has_prefix(p["name"], prefix),
                               themed=False)


async def list_ids(chat_id):
    """Люди в незавершённых списках до срока игры/12 часов, плюс уже набранные списки."""
    ids = set()
    for r in await db.q("SELECT state FROM lists WHERE chat_id=? AND roster_until>?", (chat_id, time.time())):
        st = json.loads(r["state"])
        ids |= {p["id"] for p in st.get("players", [])}
        if st.get("captain"):
            ids.add(st["captain"]["id"])
    for r in await db.q("SELECT ids FROM done_lists WHERE chat_id=? AND until>?", (chat_id, time.time())):
        ids |= set(json.loads(r["ids"]))
    return ids


async def in_other_team_list(chat_id, uid):
    key = config.team_key(chat_id)
    if not key:
        return False
    other = config.TEAMS[config.other_team(key)]["chat_id"]
    return bool(other) and uid in await list_ids(other)


async def finish_list(chat, num, st, msg_id=None):
    """Список набран: запоминаем состав до конца игры и сбрасываем сам список (шаблон остаётся)."""
    ids = [p["id"] for p in st["players"]] + ([st["captain"]["id"]] if st.get("captain") else [])
    games = await upcoming(chat)
    if games:
        until = (datetime.strptime(games[0]["dt"], FMT) - now()).total_seconds() + 90 * 60 + time.time()
    else:
        until = time.time() + 12 * 3600
    await db.x("INSERT INTO done_lists(chat_id,num,ids,until,msg_id,state) VALUES(?,?,?,?,?,?) "
               "ON CONFLICT(chat_id,num) DO UPDATE SET ids=excluded.ids, until=excluded.until, "
               "msg_id=excluded.msg_id, state=excluded.state",
               (chat, num, json.dumps(ids), until, msg_id, json.dumps(st)))
    await db.x("UPDATE lists SET state=?, msg_id=NULL, roster_until=NULL WHERE chat_id=? AND num=?",
               (empty_state(), chat, num))


async def expire_rosters(bot):
    """Очищает незаполненные составы после игры (или через 12 часов без расписания)."""
    expired = await db.q("SELECT chat_id,num FROM lists WHERE msg_id IS NOT NULL AND roster_until<=?", (time.time(),))
    for item in expired:
        chat, num = item["chat_id"], item["num"]
        async with _lock(chat, num):
            row = await db.one("SELECT * FROM lists WHERE chat_id=? AND num=?", (chat, num))
            if not row or row["roster_until"] is None or row["roster_until"] > time.time():
                continue
            state = json.loads(row["state"])
            if state.get("players") or state.get("captain"):
                state = json.loads(empty_state())
                await db.x("UPDATE lists SET state=?, roster_until=NULL WHERE chat_id=? AND num=?",
                           (json.dumps(state), chat, num))
                redraw(bot, row, state)
            else:
                await db.x("UPDATE lists SET roster_until=NULL WHERE chat_id=? AND num=?", (chat, num))


async def _post_list(bot, chat, num, row, state):
    text = full_text(row, state)
    themed = row["kind"] == "themed"
    kb = list_kb(num, themed)
    photo = row["photo"]
    if photo:
        # подпись к фото ограничена 1024 символами — если заполненный список может не влезть, шлём фото отдельно
        reserve = 0 if themed else 40 * (count_slots(row["template"]) + 1)
        if _caption_len(text) + reserve <= CAPTION_MAX:
            try:
                return await bot.send_photo(chat, photo, caption=text, reply_markup=kb)
            except TelegramBadRequest as e:
                if "too long" not in str(e).lower():
                    raise
        await bot.send_photo(chat, photo)
    return await bot.send_message(chat, text, reply_markup=kb)


def _join(row, st, action, u, prefix):
    """Нажатие 👍 / 👎 / 👑. Возвращает (новое состояние, None) или (None, текст отказа)."""
    players, cap = list(st["players"]), st.get("captain")
    me = {"id": u.id, "name": u.full_name, "username": u.username}
    in_pl = any(p["id"] == u.id for p in players)
    is_c = bool(cap and cap["id"] == u.id)
    themed = row["kind"] == "themed"

    if action == "dis":
        if not (in_pl or is_c):
            return None, "Вас нет в списке"
        return {"captain": None if is_c else cap, "players": [p for p in players if p["id"] != u.id]}, None
    if action == "cap" and themed:
        return None, "В этом списке нет места кэпа"
    if prefix and u.id not in config.GROUP_OWNER_IDS and not _has_prefix(u.full_name, prefix):
        return None, f"Без приставки встать в список нельзя. Добавьте в имя: {prefix}"

    if action == "cap":
        if not has_cap(row["template"]):
            return None, "В списке нет места кэпа"
        if cap and cap["id"] != u.id:
            return None, "Место кэпа занято"
        if is_c:
            return {"captain": None, "players": players}, None
        return {"captain": me, "players": [p for p in players if p["id"] != u.id]}, None

    if in_pl or is_c:
        return None, "Вы уже в списке"
    if themed:
        slots = json.loads(row["slots"] or "[]")
        taken = {p.get("slot") for p in players}
        idx = find_slot(slots, taken, u.full_name, u.username or "")
        if u.id in config.GROUP_OWNER_IDS and (idx is None or idx in taken):
            # у владельца ника в имени может не быть — ставим на первое свободное место
            idx = next((i for i in range(len(slots)) if i not in taken), None)
            if idx is None:
                return None, "Мест нет"
        if idx is None:
            free = ", ".join(s["label"] for i, s in enumerate(slots) if i not in taken)
            return None, f"В вашем имени «{(u.full_name or '')[:22]}» нет ника ни одного места. Свободные: {free}"
        if idx in taken:
            return None, "Это место уже занято"
        me["slot"] = idx
    elif len(players) >= count_slots(row["template"]):
        return None, "Мест нет"
    return {"captain": cap, "players": players + [me]}, None


@cb("ls")
async def on_cb(call, parts, bot):
    action, num = parts[1], int(parts[2])
    if action in ("pv", "menu"):
        return await _preview(call, action, num)
    chat, u = call.message.chat.id, call.from_user
    async with _lock(chat, num):
        row = await db.one("SELECT * FROM lists WHERE chat_id=? AND num=?", (chat, num))
        if not row:
            return await call.answer("Список удалён", show_alert=True)

        if row["roster_until"] is not None and row["roster_until"] <= time.time():
            state = json.loads(empty_state())
            await db.x("UPDATE lists SET state=?, roster_until=NULL WHERE chat_id=? AND num=?",
                       (json.dumps(state), chat, num))
            row = dict(row, state=json.dumps(state), roster_until=None)

        if action in ("mn", "mu", "go"):
            if not await has_perm(chat, u.id, "lists"):
                return await call.answer("Нет прав", show_alert=True)
            await call.answer()
            if action in ("mn", "mu"):
                mode = "name" if action == "mn" else "username"
                await db.x("UPDATE lists SET mode=? WHERE chat_id=? AND num=?", (mode, chat, num))
                return await _replace(call, f"Настройка списка №{num} (список очищен):", setup_kb(num, mode))
            state = json.loads(empty_state())
            msg = await _post_list(bot, chat, num, row, state)
            await db.x("UPDATE lists SET state=?, msg_id=? WHERE chat_id=? AND num=?",
                       (json.dumps(state), msg.message_id, chat, num))
            return await _replace(call, f"✅ Список №{num} запущен.", None)

        if not row["msg_id"] or row["msg_id"] != call.message.message_id:
            return await call.answer("Этот список неактивен", show_alert=True)
        themed = row["kind"] == "themed"  # в тематических приставка не нужна: смотрим только на ник
        prefix = "" if themed or action == "dis" else (await db.get_setting(chat, "prefix", "")).strip()
        st, refusal = _join(row, json.loads(row["state"]), action, u, prefix)
        if st and action != "dis" and await in_other_team_list(chat, u.id):
            st, refusal = None, "Вы уже записаны в списке другой команды 🙅"
        if refusal:
            return await call.answer(refusal[:195], show_alert=refusal not in ("Вы уже в списке", "Вас нет в списке"))
        if is_full(row, st):
            await finish_list(chat, num, st, row["msg_id"])
        else:
            await _save_state(chat, num, st, refresh_expiry=True)
        redraw(bot, row, st)
    await call.answer()
    from sync import schedule_enforce
    schedule_enforce(bot, chat)
