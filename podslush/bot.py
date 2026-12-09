#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
«Подслушка 6-В» — Telegram-бот.

- Ссылки: выдаёт одноразовую ссылку из очереди.
- Сообщения: принимает текст и публикует его в канал, но только от участников
  из data/members.json (или реально состоящих в канале — тогда они
  автоматически добавляются в файл).

Запуск:
    python bot.py

Переменные окружения (необязательные):
    BOT_TOKEN        — токен бота (по умолчанию вшит ниже)
    ADMIN_IDS        — id админов через запятую; по умолчанию 5737718869
    TARGET_CHAT_ID   — канал для сообщений; по умолчанию -1005994847133
    SHOW_SENDER      — "1", чтобы в канале был виден автор (по умолчанию анонимно)
"""

import html
import json
import logging
import os
import threading
import time
from datetime import datetime
from pathlib import Path

import telebot
from telebot import types

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
LINKS_FILE = DATA_DIR / "links.json"
MEMBERS_FILE = DATA_DIR / "members.json"
LOG_FILE = BASE_DIR / "bot.log"

TOKEN = os.getenv("BOT_TOKEN", "9178528201:AAEpBkhN-67D6veqf7XQqEGA5QYI9yIVLog")

TARGET_CHAT_ID = int(os.getenv("TARGET_CHAT_ID", "-1005994847133"))

DEFAULT_ADMINS = {5737718869}
_env_admins = {
    int(part)
    for part in os.getenv("ADMIN_IDS", "").replace(";", ",").split(",")
    if part.strip().lstrip("-").isdigit()
}
ADMIN_IDS = _env_admins or DEFAULT_ADMINS

SHOW_SENDER = os.getenv("SHOW_SENDER", "0") == "1"

# Ссылка, которая попадает в очередь при первом запуске
DEFAULT_LINK = "https://t.me/+E-V_xkfFJNwxNWMy"

START_TEXT = "это подслушка 6-в класса.\nвыберите действие"

MAX_MESSAGE_LEN = 2000
COOLDOWN_SECONDS = 15
LINK_COOLDOWN_SECONDS = 5
PENDING_TTL = 15 * 60

DATA_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger("podslushka")

bot = telebot.TeleBot(TOKEN, parse_mode="HTML")

_state_lock = threading.Lock()
_file_lock = threading.RLock()
pending = {}        # user_id -> время, до которого ждём сообщение
last_sent = {}      # user_id -> время последнего сообщения
last_link = {}      # user_id -> время последнего запроса ссылки


# ---------------------------------------------------------------- хранилище

def load_json(path: Path, default):
    with _file_lock:
        try:
            with path.open("r", encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return default
        except (json.JSONDecodeError, OSError):
            log.warning("Не удалось прочитать %s", path)
            return default


def save_json(path: Path, data) -> None:
    with _file_lock:
        tmp = path.with_suffix(path.suffix + ".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        tmp.replace(path)


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def ensure_data() -> None:
    if not LINKS_FILE.exists():
        save_json(
            LINKS_FILE,
            {"links": [{"url": DEFAULT_LINK, "added_at": now_iso(), "used_by": None}]},
        )
    if not MEMBERS_FILE.exists():
        save_json(
            MEMBERS_FILE,
            {
                "chat_id": TARGET_CHAT_ID,
                "chat_title": "",
                "updated_at": now_iso(),
                "members": {},
            },
        )


# ---- ссылки ---------------------------------------------------------------

def all_links() -> list[dict]:
    data = load_json(LINKS_FILE, {"links": []})
    links = data.get("links", []) if isinstance(data, dict) else []
    return [
        link
        for link in links
        if isinstance(link, dict) and str(link.get("url", "")).startswith("http")
    ]


def free_links() -> list[dict]:
    return [link for link in all_links() if not link.get("used_by")]


def add_link(url: str) -> bool:
    """Добавляет ссылку в очередь. False — такая уже есть в очереди."""
    with _file_lock:
        links = all_links()
        if any(not l.get("used_by") and l.get("url") == url for l in links):
            return False
        links.append({"url": url, "added_at": now_iso(), "used_by": None})
        save_json(LINKS_FILE, {"links": links})
        return True


def link_for_user(user_id: int) -> str | None:
    for link in all_links():
        if link.get("used_by") == user_id:
            return str(link["url"])
    return None


def issue_link(user_id: int) -> str | None:
    """
    Ссылка для пользователя: если уже получал — та же самая,
    иначе берём первую свободную и помечаем выданной ему.
    None — свободных ссылок нет.
    """
    with _file_lock:
        links = all_links()

        for link in links:
            if link.get("used_by") == user_id:
                return str(link["url"])

        for link in links:
            if not link.get("used_by"):
                link["used_by"] = user_id
                link["used_at"] = now_iso()
                save_json(LINKS_FILE, {"links": links})
                return str(link["url"])

        return None


def user_received_before(user_id: int) -> bool:
    return link_for_user(user_id) is not None


def clear_used_links() -> int:
    with _file_lock:
        links = [l for l in all_links() if not l.get("used_by")]
        save_json(LINKS_FILE, {"links": links})
        return len(links)


# ---- участники ------------------------------------------------------------

def load_members() -> dict:
    data = load_json(MEMBERS_FILE, {"members": {}})
    members = data.get("members", {}) if isinstance(data, dict) else {}
    return members if isinstance(members, dict) else {}


def is_member(user_id: int) -> bool:
    return str(user_id) in load_members()


def add_member(
    user_id: int,
    name: str = "",
    username: str = "",
    status: str = "member",
) -> bool:
    """Добавляет участника. True — его раньше не было."""
    with _file_lock:
        data = load_json(MEMBERS_FILE, {})
        members = data.get("members", {}) if isinstance(data, dict) else {}
        key = str(user_id)
        is_new = key not in members
        members[key] = {
            "name": name or members.get(key, {}).get("name", ""),
            "username": username or members.get(key, {}).get("username", ""),
            "status": status or members.get(key, {}).get("status", "member"),
            "added_at": members.get(key, {}).get("added_at", now_iso()),
        }
        data.update(
            {
                "chat_id": TARGET_CHAT_ID,
                "chat_title": data.get("chat_title", ""),
                "updated_at": now_iso(),
                "members": members,
            }
        )
        save_json(MEMBERS_FILE, data)
        return is_new


def remove_member(user_id: int) -> bool:
    with _file_lock:
        data = load_json(MEMBERS_FILE, {})
        members = data.get("members", {}) if isinstance(data, dict) else {}
        if str(user_id) not in members:
            return False
        del members[str(user_id)]
        data["members"] = members
        data["updated_at"] = now_iso()
        save_json(MEMBERS_FILE, data)
        return True


def update_chat_info() -> str:
    try:
        chat = bot.get_chat(TARGET_CHAT_ID)
    except telebot.apihelper.ApiTelegramException as exc:
        log.warning("Не удалось получить данные канала: %s", exc)
        return ""
    with _file_lock:
        data = load_json(MEMBERS_FILE, {"members": {}})
        data["chat_id"] = TARGET_CHAT_ID
        data["chat_title"] = chat.title or ""
        data["updated_at"] = now_iso()
        save_json(MEMBERS_FILE, data)
    return chat.title or ""


def sync_admins() -> int:
    """Подтягивает админов канала в members.json. Возвращает число добавленных."""
    try:
        admins = bot.get_chat_administrators(TARGET_CHAT_ID)
    except telebot.apihelper.ApiTelegramException as exc:
        log.warning("Не удалось получить админов канала: %s", exc)
        return 0
    added = 0
    for admin in admins:
        user = admin.user
        if user.is_bot:
            continue
        name = " ".join(filter(None, [user.first_name, user.last_name]))
        if add_member(user.id, name, user.username or "", admin.status):
            added += 1
    return added


def live_member_status(user_id: int) -> str | None:
    """Спрашивает у Telegram, состоит ли человек в канале."""
    try:
        member = bot.get_chat_member(TARGET_CHAT_ID, user_id)
    except telebot.apihelper.ApiTelegramException as exc:
        log.info("getChatMember(%s): %s", user_id, exc)
        return None

    if member.status in ("creator", "administrator", "member"):
        return member.status
    if member.status == "restricted" and getattr(member, "is_member", False):
        return "member"
    return None


def remember_user(user, status: str) -> None:
    name = " ".join(filter(None, [user.first_name, user.last_name]))
    add_member(user.id, name, user.username or "", status)


# ------------------------------------------------------------------ разметка

def main_keyboard() -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton("🔗Ссылки🔗", callback_data="links"),
        types.InlineKeyboardButton("🔔сообщение🔔", callback_data="message"),
    )
    return kb


def back_keyboard() -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("⬅️ Назад", callback_data="back"))
    return kb


def cancel_keyboard() -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("❌ Отмена", callback_data="back"))
    return kb


def link_keyboard(url: str) -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(types.InlineKeyboardButton("🔗 Открыть ссылку", url=url))
    kb.add(types.InlineKeyboardButton("⬅️ Назад", callback_data="back"))
    return kb


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def edit(call: types.CallbackQuery, text: str, kb=None) -> None:
    try:
        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text=text,
            reply_markup=kb,
            disable_web_page_preview=True,
        )
    except telebot.apihelper.ApiTelegramException as exc:
        log.debug("edit_message_text: %s", exc)


def send_start(chat_id: int) -> None:
    bot.send_message(chat_id, START_TEXT, reply_markup=main_keyboard())


# ------------------------------------------------------------------ команды

@bot.message_handler(commands=["start"])
def cmd_start(message: types.Message) -> None:
    send_start(message.chat.id)


@bot.message_handler(commands=["help"])
def cmd_help(message: types.Message) -> None:
    lines = [
        "<b>Как пользоваться</b>",
        "/start — главное меню",
        "",
        "🔗Ссылки🔗 — получить ссылку (одноразовая)",
        "🔔сообщение🔔 — отправить сообщение в канал (только для участников)",
    ]
    if is_admin(message.from_user.id):
        lines += [
            "",
            "<b>Команды админа</b>",
            "/id — узнать свой id",
            "/addlink https://ссылка — добавить ссылку в очередь",
            "/links — очередь ссылок",
            "/clearused — убрать выданные ссылки",
            "/members — участники из members.json",
            "/addmember ID [имя] — добавить участника вручную",
            "/delmember ID — убрать участника",
            "/syncmembers — подтянуть админов канала и данные канала",
        ]
    bot.send_message(message.chat.id, "\n".join(lines))


@bot.message_handler(commands=["id"])
def cmd_id(message: types.Message) -> None:
    bot.send_message(message.chat.id, f"Твой id: <code>{message.from_user.id}</code>")


@bot.message_handler(commands=["addlink"])
def cmd_addlink(message: types.Message) -> None:
    if not is_admin(message.from_user.id):
        bot.send_message(message.chat.id, "Эта команда только для админа.")
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip().startswith("http"):
        bot.send_message(
            message.chat.id,
            "Использование: <code>/addlink https://t.me/+xxxx</code>",
        )
        return
    url = parts[1].strip()
    if add_link(url):
        bot.send_message(
            message.chat.id,
            f"Добавлено в очередь. Свободных ссылок: <b>{len(free_links())}</b>",
        )
    else:
        bot.send_message(message.chat.id, "Такая ссылка уже есть в очереди.")


@bot.message_handler(commands=["links"])
def cmd_links(message: types.Message) -> None:
    if not is_admin(message.from_user.id):
        bot.send_message(message.chat.id, "Эта команда только для админа.")
        return
    links = all_links()
    if not links:
        bot.send_message(
            message.chat.id,
            "Очередь пуста. Добавь ссылку: <code>/addlink https://t.me/+xxxx</code>",
        )
        return
    rows = []
    for i, link in enumerate(links, 1):
        url = html.escape(str(link["url"]))
        if link.get("used_by"):
            rows.append(
                f"{i}. <s>{url}</s> — выдан(а) "
                f"<code>{link['used_by']}</code> ({html.escape(str(link.get('used_at', '')))})"
            )
        else:
            rows.append(f"{i}. {url} — <b>свободна</b>")
    bot.send_message(
        message.chat.id,
        f"<b>Очередь ссылок</b> (свободных: {len(free_links())})\n\n" + "\n".join(rows),
        disable_web_page_preview=True,
    )


@bot.message_handler(commands=["clearused"])
def cmd_clearused(message: types.Message) -> None:
    if not is_admin(message.from_user.id):
        bot.send_message(message.chat.id, "Эта команда только для админа.")
        return
    left = clear_used_links()
    bot.send_message(
        message.chat.id, f"Выданные ссылки убраны. Свободных: <b>{left}</b>"
    )


@bot.message_handler(commands=["members"])
def cmd_members(message: types.Message) -> None:
    if not is_admin(message.from_user.id):
        bot.send_message(message.chat.id, "Эта команда только для админа.")
        return
    data = load_json(MEMBERS_FILE, {})
    members = data.get("members", {}) if isinstance(data, dict) else {}
    if not members:
        bot.send_message(
            message.chat.id,
            "Список пуст. Добавь: <code>/addmember ID имя</code> "
            "или <code>/syncmembers</code>.",
        )
        return
    rows = []
    for uid, info in list(members.items())[:100]:
        name = html.escape(str(info.get("name", "")))
        username = info.get("username", "")
        who = f"@{html.escape(username)}" if username else "без username"
        status = html.escape(str(info.get("status", "")))
        rows.append(f"• <code>{html.escape(str(uid))}</code> — {name} ({who}), {status}")
    title = html.escape(str(data.get("chat_title", "")))
    head = f"<b>Участники</b> ({len(members)})"
    if title:
        head += f"\nКанал: {title} (<code>{TARGET_CHAT_ID}</code>)"
    bot.send_message(message.chat.id, head + "\n\n" + "\n".join(rows))


@bot.message_handler(commands=["addmember"])
def cmd_addmember(message: types.Message) -> None:
    if not is_admin(message.from_user.id):
        bot.send_message(message.chat.id, "Эта команда только для админа.")
        return
    parts = message.text.split(maxsplit=2)
    if len(parts) < 2 or not parts[1].strip().isdigit():
        bot.send_message(
            message.chat.id,
            "Использование: <code>/addmember ID [имя]</code>",
        )
        return
    uid = int(parts[1].strip())
    name = parts[2].strip() if len(parts) > 2 else ""
    created = add_member(uid, name, "", "member")
    bot.send_message(
        message.chat.id,
        ("Добавлен" if created else "Обновлён")
        + f": <code>{uid}</code> {html.escape(name)}",
    )


@bot.message_handler(commands=["delmember"])
def cmd_delmember(message: types.Message) -> None:
    if not is_admin(message.from_user.id):
        bot.send_message(message.chat.id, "Эта команда только для админа.")
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip().isdigit():
        bot.send_message(message.chat.id, "Использование: <code>/delmember ID</code>")
        return
    uid = int(parts[1].strip())
    if remove_member(uid):
        bot.send_message(message.chat.id, f"Удалён: <code>{uid}</code>")
    else:
        bot.send_message(message.chat.id, "Такого участника нет в списке.")


@bot.message_handler(commands=["syncmembers"])
def cmd_syncmembers(message: types.Message) -> None:
    if not is_admin(message.from_user.id):
        bot.send_message(message.chat.id, "Эта команда только для админа.")
        return
    title = update_chat_info()
    added = sync_admins()
    bot.send_message(
        message.chat.id,
        f"Канал: <b>{html.escape(title or str(TARGET_CHAT_ID))}</b>\n"
        f"Добавлено новых админов: <b>{added}</b>\n"
        f"Всего в файле: <b>{len(load_members())}</b>",
    )


@bot.message_handler(commands=["cancel"])
def cmd_cancel(message: types.Message) -> None:
    with _state_lock:
        pending.pop(message.from_user.id, None)
    send_start(message.chat.id)


# ------------------------------------------------------------------- кнопки

@bot.callback_query_handler(func=lambda call: True)
def on_callback(call: types.CallbackQuery) -> None:
    data = call.data or ""
    user_id = call.from_user.id

    if data == "links":
        if is_admin(user_id):
            edit(
                call,
                "<b>🔗 Ссылки (админ)</b>\n\n"
                f"Свободных ссылок: <b>{len(free_links())}</b>\n"
                f"Выдано: <b>{len(all_links()) - len(free_links())}</b>\n\n"
                "• /addlink https://t.me/+xxxx — добавить ссылку\n"
                "• /links — очередь\n"
                "• /clearused — убрать выданные",
                back_keyboard(),
            )
            return

        now = time.time()
        wait_left = LINK_COOLDOWN_SECONDS - (now - last_link.get(user_id, 0))
        if wait_left > 0:
            bot.answer_callback_query(
                call.id,
                f"Подожди {int(wait_left) + 1} сек.",
                show_alert=True,
            )
            return
        last_link[user_id] = now

        again = user_received_before(user_id)
        url = issue_link(user_id)

        if not url:
            edit(
                call,
                "<b>🔗 Ссылки</b>\n\n"
                "Свободных ссылок пока нет.\n"
                "Напиши админу — он добавит новую.",
                back_keyboard(),
            )
            return

        note = (
            "\n\n<i>Ты уже получал(а) эту ссылку раньше.</i>"
            if again
            else "\n\n<i>Ссылка одноразовая: сработает только один раз.</i>"
        )
        edit(
            call,
            "<b>🔗 Твоя ссылка</b>\n\n"
            f"<code>{html.escape(url)}</code>"
            "\n\nЗаявку на вступление одобрит админ в чате."
            f"{note}",
            link_keyboard(url),
        )

    elif data == "message":
        with _state_lock:
            pending[user_id] = time.time() + PENDING_TTL
        edit(
            call,
            "🔔 <b>Сообщение</b>\n\n"
            "Напиши сообщение одним текстом — оно уйдёт в канал.\n"
            "Отправлять могут только участники канала.\n"
            "Если передумал — нажми «Отмена».",
            cancel_keyboard(),
        )

    elif data == "back":
        with _state_lock:
            pending.pop(user_id, None)
        edit(call, START_TEXT, main_keyboard())


# ------------------------------------------------------------------- текст

@bot.message_handler(
    func=lambda m: not (m.text or "").startswith("/"),
    content_types=["text"],
)
def on_text(message: types.Message) -> None:
    user = message.from_user
    now = time.time()

    with _state_lock:
        deadline = pending.get(user.id)
        if not deadline or deadline < now:
            pending.pop(user.id, None)
            waiting = False
        else:
            waiting = True

    if not waiting:
        bot.send_message(
            message.chat.id,
            "Выбери действие на клавиатуре 👇",
            reply_markup=main_keyboard(),
        )
        return

    text = (message.text or "").strip()
    if not text:
        bot.send_message(message.chat.id, "Сообщение пустое, напиши текст.")
        return
    if len(text) > MAX_MESSAGE_LEN:
        bot.send_message(
            message.chat.id,
            f"Слишком длинно ({len(text)} символов). Максимум — {MAX_MESSAGE_LEN}.",
        )
        return

    if not is_admin(user.id):
        wait_left = COOLDOWN_SECONDS - (now - last_sent.get(user.id, 0))
        if wait_left > 0:
            bot.send_message(
                message.chat.id,
                f"Слишком часто. Подожди {int(wait_left) + 1} сек.",
            )
            return

    # 1) проверка по members.json
    member_status = None
    if is_member(user.id):
        member_status = "member"
    else:
        # 2) если в файле нет — спрашиваем Telegram, вдруг он реально в канале
        member_status = live_member_status(user.id)
        if member_status:
            remember_user(user, member_status)

    if not member_status:
        with _state_lock:
            pending.pop(user.id, None)
        bot.send_message(
            message.chat.id,
            "❌ Тебя нет в списке участников канала, поэтому сообщение не отправлено.",
            reply_markup=main_keyboard(),
        )
        return

    with _state_lock:
        pending.pop(user.id, None)
        last_sent[user.id] = now

    if SHOW_SENDER:
        who = f"@{user.username}" if user.username else f"{user.first_name} (id {user.id})"
        header = f"🔔 <b>Новое сообщение</b>\nОт: {html.escape(who)}\n\n"
    else:
        header = "🔔 <b>Новое сообщение</b>\n\n"

    try:
        bot.send_message(
            TARGET_CHAT_ID,
            header + html.escape(text),
            disable_web_page_preview=True,
        )
    except telebot.apihelper.ApiTelegramException as exc:
        log.warning("Не удалось отправить в канал %s: %s", TARGET_CHAT_ID, exc)
        bot.send_message(
            message.chat.id,
            "⚠️ Не получилось отправить сообщение в канал. "
            "Проверь, что бот админ и может писать.",
            reply_markup=main_keyboard(),
        )
        return

    bot.send_message(
        message.chat.id,
        "✅ Сообщение отправлено в канал.",
        reply_markup=main_keyboard(),
    )


# -------------------------------------------------------------------- запуск

def main() -> None:
    ensure_data()
    title = update_chat_info()
    added = sync_admins()
    log.info(
        "Канал: %s (%s), админов добавлено: %s, участников в файле: %s",
        title or "?",
        TARGET_CHAT_ID,
        added,
        len(load_members()),
    )

    me = bot.get_me()
    log.info("Бот @%s запущен, админы: %s", me.username, sorted(ADMIN_IDS))

    bot.set_my_commands(
        [
            types.BotCommand("start", "Главное меню"),
            types.BotCommand("help", "Помощь"),
        ]
    )

    while True:
        try:
            bot.infinity_polling(skip_pending=True, timeout=30)
        except Exception as exc:  # сеть, рестарт и т.п. — не падаем
            log.exception("Ошибка поллинга: %s", exc)
            time.sleep(5)


if __name__ == "__main__":
    main()
