"""
TELEGRAM: отправка сообщений/кнопок, команды бота, действия админа
(одобрение/блок/рассылка/вайтлист), тексты статусов и обработка апдейтов.
"""

import json
import threading
import time
import urllib.parse
import urllib.request
import uuid

import config
from config import (MAX_USERS_DEFAULT, ROLES, ROLE_DEFAULTS, STATE,
                    TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, WEBAPP_URL, fmt_dur, log, stkey)
from db import (audit_logs_list, count_approved, load_targets, notification_log_add,
                setting_get, setting_set, ticket_close, ticket_count, ticket_create,
                ticket_get, ticket_open_count, ticket_reply, tickets_all, tickets_user,
                user_get, user_set_permissions, user_set_role, user_set_status,
                user_upsert_request, users_approved_ids, users_list)
from narxoz import ApiError, Auth, _request, drop_user_auth, get_auth_for
from metrics import metrics_text

_tg_chat_id = TELEGRAM_CHAT_ID


def _tg_resolve_chat_id():
    global _tg_chat_id
    if not TELEGRAM_BOT_TOKEN or not _tg_chat_id or not str(_tg_chat_id).startswith("@"):
        return
    want = str(_tg_chat_id).lstrip("@").lower()
    try:
        _, body = _request(
            "GET", f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates")
        for upd in reversed(json.loads(body).get("result", [])):
            chat = (upd.get("message") or upd.get("edited_message") or {}).get("chat", {})
            if str(chat.get("username", "")).lower() == want:
                _tg_chat_id = str(chat["id"])
                return
    except Exception as e:
        log.warning("getUpdates: %s", e)


_sent = {}                 # (chat_id, hash) -> ts последней отправки
_sent_lock = threading.Lock()
DEDUP_WINDOW = 600         # одинаковый текст одному юзеру — не чаще раза в 10 мин
SEP = "\n------------------------\n"   # простой разделитель


def _is_dup(chat_id, text):
    """Несколько целей на один поток шлют идентичный текст — схлопываем в одно."""
    key = (str(chat_id), hash(text))
    now = time.time()
    with _sent_lock:
        if now - _sent.get(key, 0) < DEDUP_WINDOW:
            return True
        _sent[key] = now
        if len(_sent) > 4000:
            for k in [k for k, ts in _sent.items() if now - ts > DEDUP_WINDOW]:
                _sent.pop(k, None)
    return False


def notify_user(chat_id, text, dedup=True):
    if dedup and _is_dup(chat_id, text):
        return
    log.info("TG[%s]: %s", chat_id, text.replace("\n", " | "))
    if not TELEGRAM_BOT_TOKEN or not chat_id:
        return
    try:
        _request("POST", f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
                 json_body={"chat_id": str(chat_id), "text": text,
                            "disable_web_page_preview": True})
        if chat_id:
            try:
                notification_log_add(chat_id, "telegram", "Уведомление", text)
            except Exception:
                pass
    except Exception as e:
        log.warning("notify_user %s: %s", chat_id, e)


def notify(text):
    notify_user(config.OWNER_ID or _tg_chat_id, text)


def tg_send_document(chat_id, filename, data, caption=""):
    """multipart/form-data вручную — ради одного файла тащить requests незачем."""
    if not TELEGRAM_BOT_TOKEN or not chat_id:
        return False
    crlf = "\r\n"
    b = "----narxoz" + uuid.uuid4().hex
    head = []
    for k, v in (("chat_id", str(chat_id)), ("caption", caption)):
        head.append(f'--{b}{crlf}Content-Disposition: form-data; name="{k}"'
                    f"{crlf}{crlf}{v}{crlf}")
    head.append(f'--{b}{crlf}Content-Disposition: form-data; name="document"; '
                f'filename="{filename}"{crlf}'
                f"Content-Type: application/octet-stream{crlf}{crlf}")
    body = "".join(head).encode("utf-8") + data + f"{crlf}--{b}--{crlf}".encode("utf-8")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendDocument", data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={b}"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status == 200
    except Exception as e:
        log.warning("sendDocument: %s", e)
        return False


def tg_api(method, **params):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    _, body = _request("GET", url)
    return json.loads(body)


def tg_post(method, payload):
    try:
        _request("POST", f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}",
                 json_body=payload)
    except Exception as e:
        log.warning("tg_post %s: %s", method, e)


def set_bot_commands():
    """Регистрирует меню команд в Telegram."""
    if not TELEGRAM_BOT_TOKEN:
        return
    common = [
        {"command": "app", "description": "Панель управления (мини-апп)"},
        {"command": "my", "description": "Мои записанные предметы и группы"},
        {"command": "schedule", "description": "Расписание на сегодня"},
        {"command": "week", "description": "Расписание на неделю"},
        {"command": "targets", "description": "Мои активные слежки"},
        {"command": "login", "description": "Вход / регистрация (du.narxoz.kz)"},
        {"command": "status", "description": "Статус аккаунта и слежек"},
        {"command": "support", "description": "Служба поддержки: /support <текст>"},
        {"command": "help", "description": "Справка по всем командам"},
    ]
    tg_post("setMyCommands", {"commands": common})
    if config.OWNER_ID:
        owner = common + [
            {"command": "users", "description": "Список пользователей"},
            {"command": "pending", "description": "Заявки на доступ"},
            {"command": "role", "description": "Роль: /role <id> <role>"},
            {"command": "roles", "description": "Статистика по ролям"},
            {"command": "mode", "description": "Режим: /mode <reg|add_drop|cal>"},
            {"command": "audit", "description": "Журнал аудита записей и откатов"},
            {"command": "approve", "description": "Одобрить: /approve <id>"},
            {"command": "block", "description": "Заблокировать: /block <id>"},
            {"command": "add", "description": "Вайтлист: /add @username"},
            {"command": "tickets", "description": "Обращения в поддержку"},
            {"command": "reply", "description": "Ответить: /reply <id> <текст>"},
            {"command": "broadcast", "description": "Рассылка: /broadcast <текст>"},
            {"command": "setmax", "description": "Лимит юзеров: /setmax <N>"},
            {"command": "stats", "description": "Статистика проверок"},
            {"command": "metrics", "description": "Нагрузка (CPU, RAM, RPS)"},
        ]
        tg_post("setMyCommands",
                {"commands": owner, "scope": {"type": "chat", "chat_id": int(config.OWNER_ID)}})


def tg_answer_callback(cid, text=""):
    try:
        tg_api("answerCallbackQuery", callback_query_id=cid, text=text)
    except Exception:
        pass


def tg_drain():
    if not TELEGRAM_BOT_TOKEN:
        return
    try:
        res = tg_api("getUpdates", offset=-1, timeout=0).get("result", [])
        if res:
            STATE["tg_offset"] = res[-1]["update_id"] + 1
    except Exception as e:
        log.warning("tg_drain: %s", e)


def send_app_button(chat_id):
    if not TELEGRAM_BOT_TOKEN or not chat_id:
        return
    if not WEBAPP_URL:
        notify_user(chat_id, "Мини-апп не настроен (нет WEBAPP_URL).")
        return
    payload = {
        "chat_id": str(chat_id),
        "text": "Панель управления Narxoz:",
        "reply_markup": {"inline_keyboard": [[
            {"text": "Открыть мини-апп", "web_app": {"url": WEBAPP_URL}}]]},
    }
    try:
        _request("POST", f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
                 json_body=payload)
    except Exception as e:
        log.warning("send_app_button: %s", e)


def notify_new_request(tg_id, name, username):
    if not config.OWNER_ID or not TELEGRAM_BOT_TOKEN:
        return
    uname_str = f"@{username}" if username else "—"
    payload = {
        "chat_id": str(config.OWNER_ID),
        "text": (
            f"Новая заявка на доступ{SEP}"
            f"Имя: {name or '—'}\n"
            f"Telegram: {uname_str}\n"
            f"ID: {tg_id}"
        ),
        "reply_markup": {"inline_keyboard": [[
            {"text": "Одобрить", "callback_data": f"ap:{tg_id}"},
            {"text": "Заблокировать", "callback_data": f"bl:{tg_id}"}]]},
    }
    try:
        _request("POST", f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
                 json_body=payload)
    except Exception as e:
        log.warning("notify_new_request: %s", e)


def notify_new_ticket(ticket_id, tg_id, name, username, text, attempts_count=1, is_approved=False):
    if not config.OWNER_ID or not TELEGRAM_BOT_TOKEN:
        return
    uname_str = f"@{username}" if username else "—"
    st_info = "одобрен" if is_approved else f"не одобрен ({attempts_count}/3)"
    payload = {
        "chat_id": str(config.OWNER_ID),
        "text": (
            f"Обращение #{ticket_id} — поддержка{SEP}"
            f"От: {name or '—'} ({uname_str}), ID: {tg_id}\n"
            f"Статус: {st_info}{SEP}"
            f"{text}{SEP}"
            f"/reply {ticket_id} <текст ответа>"
        ),
        "reply_markup": {"inline_keyboard": [[
            {"text": f"Ответить #{ticket_id}", "callback_data": f"tk:{ticket_id}"},
            {"text": "Одобрить доступ", "callback_data": f"ap:{tg_id}"}]]},
    }
    try:
        _request("POST", f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
                 json_body=payload)
    except Exception as e:
        log.warning("notify_new_ticket: %s", e)


def notify_ticket_reply(ticket_id, tg_id, reply_text):
    if not TELEGRAM_BOT_TOKEN or not tg_id:
        return
    msg = f"Ответ поддержки на обращение #{ticket_id}{SEP}{reply_text}\n\nИстория: /app"
    notify_user(tg_id, msg, dedup=False)


def tickets_admin_text(status=None):
    ts = tickets_all(status=status, limit=15)
    open_cnt = ticket_open_count()
    if not ts:
        msg = "Обращений пока нет." if not status else f"Нет обращений со статусом '{status}'."
        return f"Поддержка\n{msg}"
    lines = [f"Обращения в поддержку — всего {len(ts)}, ожидают ответа: {open_cnt}\n"]
    for t in ts:
        if t["status"] == "open":
            st = "[открыто]"
        elif t["status"] == "replied":
            st = "[отвечено]"
        else:
            st = "[закрыто]"
        uname = f"@{t['user_username']}" if t.get("user_username") else (t.get("user_name") or str(t["tg_id"]))
        lines.append(f"{st} #{t['id']} — {uname} (ID: {t['tg_id']})")
        lines.append(f"  {t['text'][:80]}")
        if t.get("reply"):
            lines.append(f"  > {t['reply'][:60]}")
        lines.append("")
    lines.append("/reply <id> <текст> — ответить")
    return "\n".join(lines).strip()


def user_support_text(tg_id, is_approved, count):
    ts = tickets_user(tg_id, limit=5)
    if is_approved:
        limit_line = "Обращений без ограничений (доступ одобрен)."
    else:
        rem = max(0, 3 - count)
        limit_line = f"Использовано обращений: {count}/3 (осталось: {rem})."
    lines = [
        "Служба поддержки",
        limit_line,
        "",
        "Отправить вопрос:",
        "/support <текст вашего вопроса>",
    ]
    if ts:
        lines.append("\nВаши обращения:")
        for t in ts:
            if t["status"] == "open":
                st = "[открыто]"
            elif t["status"] == "replied":
                st = "[отвечено]"
            else:
                st = "[закрыто]"
            lines.append(f"{st} #{t['id']}  {t['text'][:70]}")
            if t.get("reply"):
                lines.append(f"  > {t['reply'][:70]}")
    lines.append("\nИстория в мини-апп: /app")
    return "\n".join(lines).strip()


# --- admin actions (общие для команд/кнопок/мини-аппа) ---

def admin_approve(tg_id):
    rec = user_get(tg_id)
    if not rec:
        return False, "нет такой заявки"
    maxu = int(setting_get("max_users", MAX_USERS_DEFAULT))
    if rec["status"] != "approved" and count_approved() >= maxu:
        return False, f"лимит юзеров исчерпан ({maxu})"
    user_set_status(tg_id, "approved")
    drop_user_auth(tg_id)
    name = rec.get("name") or rec.get("username") or str(tg_id)
    notify_user(tg_id,
        f"Доступ одобрен!\n"
        f"Добро пожаловать, {name}.\n\n"
        f"Доступные команды:\n"
        f"/app — открыть панель управления\n"
        f"/my — мои потоки и предметы\n"
        f"/schedule — расписание на сегодня\n"
        f"/week — расписание на неделю\n"
        f"/targets — мои слежки\n"
        f"/help — список всех команд"
    )
    return True, "одобрен"


def admin_block(tg_id):
    if not user_get(tg_id):
        return False, "нет такого юзера"
    user_set_status(tg_id, "blocked")
    drop_user_auth(tg_id)
    notify_user(tg_id, "Доступ заблокирован. Если это ошибка — напишите в поддержку: /support")
    return True, "заблокирован"


def admin_set_role(tg_id, role):
    role_norm = str(role).strip().lower()
    if role_norm not in ROLES:
        return False, f"Недопустимая роль. Доступные роли: {', '.join(ROLES.keys())}"
    rec = user_get(tg_id)
    if not rec:
        return False, "Пользователь не найден"
    user_set_role(tg_id, role_norm)
    drop_user_auth(tg_id)
    role_meta = ROLES.get(role_norm, {})
    notify_user(tg_id, f"🎉 Вам назначена новая роль: {role_meta.get('badge', role_norm)} ({role_meta.get('title', '')}).\nОткройте /app для просмотра обновленных возможностей.")
    return True, f"Роль {role_meta.get('badge', role_norm)} успешно установлена."


def admin_set_perm(tg_id, perm_name, is_enabled):
    rec = user_get(tg_id)
    if not rec:
        return False, "Пользователь не найден"
    try:
        perms = json.loads(rec.get("permissions") or "{}")
    except Exception:
        perms = {}
    perms[perm_name] = bool(is_enabled)
    user_set_permissions(tg_id, perms)
    drop_user_auth(tg_id)
    st_str = "включено" if is_enabled else "отключено"
    notify_user(tg_id, f"⚙️ Администратор обновил ваше разрешение: {perm_name} ➡️ {st_str}.")
    return True, f"Разрешение {perm_name}={is_enabled} сохранено."


def roles_summary_text():
    users = users_list()
    by_role = {}
    for u in users:
        r = u.get("role") or "student"
        by_role[r] = by_role.get(r, 0) + 1
    lines = ["👥 Распределение пользователей по ролям:\n"]
    for r_key, r_meta in ROLES.items():
        cnt = by_role.get(r_key, 0)
        lines.append(f"• {r_meta['badge']} ({r_meta['title']}): {cnt} чел.")
    lines.append(f"\nВсего в базе: {len(users)} чел.")
    lines.append("Назначить роль: /role <id> <название_роли>")
    return "\n".join(lines)


def audit_summary_text():
    logs, total = audit_logs_list(limit=12)
    if not logs:
        return "Журнал аудита операций пуст."
    lines = [f"🛡 Журнал безопасных операций и откатов (всего {total}):\n"]
    for l in logs:
        st_icon = "✅" if l["status"] == "success" else ("🛡" if l["status"] == "rollback_ok" else "🚨")
        u_info = f"ID:{l['tg_id']}" + (f" (@{l['user_name']})" if l.get("user_name") else "")
        t_str = time.strftime("%H:%M:%S", time.localtime(l["created_at"]))
        lines.append(f"{st_icon} [{t_str}] {l['action']} · {u_info}")
        lines.append(f"  {l.get('message') or l.get('details') or ''}")
        lines.append("")
    return "\n".join(lines).strip()


def broadcast(text, role_filter=None):
    all_users = users_list()
    ids = set()
    for u in all_users:
        if u.get("status") == "approved":
            if not role_filter or (u.get("role") or "student") == role_filter:
                ids.add(u["tg_id"])
    if config.OWNER_ID and (not role_filter or role_filter in ("owner", "admin")):
        ids.add(int(config.OWNER_ID))
    for uid in ids:
        notify_user(uid, f"📢 [Объявление]\n{text}", dedup=False)
    return len(ids)


# --- вайтлист по @username (админ добавляет заранее -> авто-одобрение при входе) ---

def preapproved_list():
    try:
        return json.loads(setting_get("preapproved", "[]"))
    except Exception:
        return []


def preapproved_add(u):
    lst = preapproved_list()
    if u and u not in lst:
        lst.append(u)
        setting_set("preapproved", json.dumps(lst))


def preapproved_remove(u):
    setting_set("preapproved", json.dumps([x for x in preapproved_list() if x != u]))


def admin_preapprove(username):
    u = (username or "").lstrip("@").strip().lower()
    if not u:
        return False, "нужен @username"
    preapproved_add(u)
    for rec in users_list():
        if (rec.get("username") or "").lower() == u and rec["status"] != "approved":
            ok, msg = admin_approve(rec["tg_id"])
            if ok:
                preapproved_remove(u)
            return ok, f"@{u}: {msg}"
    return True, f"@{u} добавлен в вайтлист (авто-одобрение при входе)."


def maybe_auto_approve(tg_id, username):
    """При заявке: если @username в вайтлисте — одобрить и снять из списка."""
    u = (username or "").lower()
    if u and u in preapproved_list():
        ok, _ = admin_approve(tg_id)
        if ok:
            preapproved_remove(u)
        return ok
    return False


def users_text(only_pending=False):
    us = users_list()
    if only_pending:
        us = [u for u in us if u["status"] == "pending"]
    if not us:
        return "Список пуст."
    title = f"Заявки на доступ ({len(us)}):" if only_pending else f"Пользователи ({len(us)}):"
    lines = [title]
    for u in us:
        who = u.get("name") or u.get("username") or str(u["tg_id"])
        uname = f" (@{u['username']})" if u.get("username") else ""
        role_b = ROLES.get(u.get("role") or "student", {}).get("badge", "🎓 Студент")
        lines.append(f"• {who}{uname} [{role_b}] [ID: {u['tg_id']}] — {u['status']}")
    if only_pending:
        lines.append("\nОдобрить: /approve <id>")
    return "\n".join(lines)


def status_text():
    up = time.time() - STATE["start_time"]
    approved = count_approved()
    max_u = setting_get("max_users", MAX_USERS_DEFAULT)
    mode = setting_get("system_mode", "registration")
    mode_titles = {"registration": "Регистрация потоков", "add_drop": "Период Add/Drop", "calendar_only": "Календарь (только просмотр)", "maintenance": "Техобслуживание"}
    lines = [
        "Статус системы:",
        f"Режим: {mode_titles.get(mode, mode)}",
        f"Аптайм: {fmt_dur(up)}",
        f"Проверок: {STATE['checks']}",
        f"Пользователи: {approved} из {max_u} одобрено",
        f"Ошибок: {STATE['errors_total']} (подряд: {STATE['consec_errors']})",
    ]
    targets = load_targets(config.OWNER_ID or 0)
    if targets:
        lines.append(f"\nСлежки владельца ({len(targets)}):")
        for t in targets:
            mode_t = "авто" if t.get("auto_register") else "увед"
            st = STATE["target_status"].get(stkey(config.OWNER_ID, t.get("id")), "—")
            name = t.get("stream_code") or t.get("name") or "—"
            lines.append(f"• {name} [{mode_t}]: {st}")
    if STATE["last_error"]:
        lines.append(f"\nПоследняя ошибка: {STATE['last_error']}")
    return "\n".join(lines)


def stats_text():
    up = time.time() - STATE["start_time"]
    rate = STATE["checks"] / (up / 60) if up > 0 else 0
    return (
        "Аналитика:\n"
        f"Проверок: {STATE['checks']} (темп: {rate:.1f}/мин)\n"
        f"Пользователей: {len(users_list())} всего, {count_approved()} одобрено\n"
        f"Ошибок: {STATE['errors_total']} (подряд: {STATE['consec_errors']})\n"
        f"Аптайм: {fmt_dur(up)}"
    )


def user_status_text(tg_id, status):
    if status == "pending":
        return "Заявка на рассмотрении. Ожидайте одобрения администратора."
    if status == "blocked":
        return "Доступ заблокирован. Обратитесь в поддержку: /support"
    if status == "none":
        return "Нет доступа. Зарегистрируйтесь через /login или откройте /app."
    
    rec = user_get(tg_id)
    role = rec.get("role") or "student" if rec else "student"
    role_meta = ROLES.get(role, {})
    mode = setting_get("system_mode", "registration")

    ts = load_targets(tg_id)
    lines = [
        f"Доступ активен · Роль: {role_meta.get('badge', role)} ({role_meta.get('title', '')})",
        f"Режим системы: {'Add/Drop' if mode == 'add_drop' else 'Регистрация'}"
    ]
    if not ts:
        lines.append("\nАктивных слежек нет (выберите потоки в /app).")
        return "\n".join(lines)
    lines.append(f"\nСлежек: {len(ts)}:")
    for t in ts:
        status_code = STATE["target_status"].get(stkey(tg_id, t.get("id")), "ожидание проверки")
        name = t.get("stream_code") or t.get("name") or "—"
        mode_t = "авто-запись (Rollback Shield)" if t.get("auto_register") else "уведомление"
        enabled_str = "вкл" if t.get("enabled") else "выкл"
        lines.append(f"• {name} [{mode_t}, {enabled_str}]: {status_code}")
    return "\n".join(lines)
    for t in ts:
        status_code = STATE["target_status"].get(stkey(tg_id, t.get("id")), "ожидание проверки")
        name = t.get("stream_code") or t.get("name") or "—"
        mode = "авто" if t.get("auto_register") else "увед"
        enabled_str = "вкл" if t.get("enabled") else "выкл"
        lines.append(f"• {name} [{mode}, {enabled_str}]: {status_code}")
    return "\n".join(lines)


def fmt_my_streams(items):
    reg = [x for x in items if x.get("registered")]
    not_reg = [x for x in items if not x.get("registered")]
    if not items:
        return "Список предметов пуст."
    lines = [f"Мои потоки (записано: {len(reg)} из {len(items)}):"]
    for x in reg:
        lines.append(f"\n• {x.get('name', '—')}")
        code = x.get('code') or '—'
        teacher = x.get('teacher') or 'не указан'
        lines.append(f"  Поток: {code} | Преподаватель: {teacher}")
        slots = x.get("slots") or []
        if slots:
            slot_strs = [f"{sl.get('day')} {sl.get('time')} (ауд. {sl.get('room') or '—'})" for sl in slots]
            lines.append(f"  Пары: {', '.join(slot_strs)}")
        students = x.get('students', 0)
        capacity = x.get('capacity', 0)
        free = x.get('free', 0)
        if capacity:
            lines.append(f"  Места: {students}/{capacity} (свободно: {free})")
    if not_reg:
        lines.append(f"\nБез потока ({len(not_reg)}):")
        for x in not_reg:
            lines.append(f"• {x.get('name', '—')} (выберите поток в /app)")
    return "\n".join(lines).strip()


def fmt_schedule_today(items):
    from services import local_now, _in_semester, DOW_IDX
    now = local_now()
    in_sem = _in_semester(now)
    start_d = setting_get("acad_start", "")
    end_d = setting_get("acad_end", "")
    day_name = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"][now.tm_wday]
    day_code = DOW_IDX[now.tm_wday]

    today_slots = []
    reg = [x for x in items if x.get("registered")]
    for x in reg:
        for sl in x.get("slots") or []:
            if (sl.get("day") or "").upper() == day_code:
                today_slots.append({
                    "name": x.get("name"),
                    "code": x.get("code"),
                    "teacher": x.get("teacher"),
                    "time": sl.get("time", ""),
                    "room": sl.get("room", "—"),
                    "building": sl.get("building", "")
                })
    today_slots.sort(key=lambda s: s["time"])

    lines = [f"Расписание на сегодня ({day_name}, {now.tm_mday}.{now.tm_mon:02d}.{now.tm_year}):\n"]
    if not in_sem:
        today_iso = time.strftime("%Y-%m-%d", now)
        if start_d and today_iso < start_d:
            lines.append(f"Каникулы. Семестр начнётся {start_d}.\n")
        elif end_d and today_iso > end_d:
            lines.append(f"Семестр окончен ({end_d}).\n")
        else:
            lines.append("Учебный семестр не активен.\n")
        if today_slots:
            lines.append(f"Занятия в этот день недели ({day_name}):")
    else:
        lines.append(f"Занятий сегодня: {len(today_slots)}")

    if not today_slots:
        lines.append("Занятий нет.")
    else:
        for s in today_slots:
            bld = f", корп. {s['building']}" if s['building'] else ""
            teacher = f"\n  Преподаватель: {s['teacher']}" if s['teacher'] else ""
            lines.append(f"• {s['time']} — {s['name']} ({s['code']})\n  Аудитория: {s['room']}{bld}{teacher}")
    return "\n".join(lines).strip()


def fmt_schedule_week(items):
    day_labels = [
        ("MONDAY", "Понедельник"),
        ("TUESDAY", "Вторник"),
        ("WEDNESDAY", "Среда"),
        ("THURSDAY", "Четверг"),
        ("FRIDAY", "Пятница"),
        ("SATURDAY", "Суббота"),
    ]
    reg = [x for x in items if x.get("registered")]
    if not reg:
        return "Вы пока не записаны ни на один поток. Выбрать потоки: /app"

    lines = ["Расписание на неделю:\n"]
    total_classes = 0
    for code, label in day_labels:
        slots = []
        for x in reg:
            for sl in x.get("slots") or []:
                if (sl.get("day") or "").upper() == code:
                    slots.append({
                        "name": x.get("name"),
                        "code": x.get("code"),
                        "teacher": x.get("teacher"),
                        "time": sl.get("time", ""),
                        "room": sl.get("room", "—")
                    })
        slots.sort(key=lambda s: s["time"])
        total_classes += len(slots)
        if slots:
            lines.append(f"{label} ({len(slots)}):")
            for s in slots:
                lines.append(f"  • {s['time']} — {s['name']} ({s['code']}, ауд. {s['room']})")
            lines.append("")
    if total_classes == 0:
        lines.append("Занятий на неделе нет.")
    else:
        lines.append(f"Всего пар в неделю: {total_classes}")
    return "\n".join(lines).strip()


def fmt_targets(targets, tg_id):
    if not targets:
        return "У вас нет активных слежек. Добавить можно в /app (вкладка «Предметы»)."
    lines = [f"Мои слежки ({len(targets)}):\n"]
    for t in targets:
        status_code = STATE["target_status"].get(stkey(tg_id, t.get("id")), "ожидание проверки")
        name = t.get("stream_code") or t.get("name") or "—"
        mode = "авто-запись" if t.get("auto_register") else "уведомление"
        chain = t.get("chain") or []
        chain_str = f" | цепочка из {len(chain)+1} потоков" if chain else ""
        enabled_str = "активна" if t.get("enabled") else "приостановлена"
        lines.append(f"• {name} [{mode}{chain_str}] — {enabled_str}\n  Статус: {status_code}")
    lines.append("\nУправление слежками: /app → Цели")
    return "\n".join(lines).strip()



def poll_commands():
    if not TELEGRAM_BOT_TOKEN:
        return
    try:
        data = tg_api("getUpdates", offset=STATE["tg_offset"], timeout=0)
    except Exception as e:
        log.debug("getUpdates: %s", e)
        return
    for upd in data.get("result", []):
        STATE["tg_offset"] = upd["update_id"] + 1
        try:
            _handle_update(upd)
        except Exception as e:
            log.warning("update handle: %s", e)


def _handle_update(upd):
    is_owner = lambda i: config.OWNER_ID and str(i) == str(config.OWNER_ID)

    cq = upd.get("callback_query")
    if cq:
        frm = str((cq.get("from") or {}).get("id"))
        d = cq.get("data", "")
        if is_owner(frm):
            if d.startswith("ap:") or d.startswith("bl:"):
                tid = d.split(":", 1)[1]
                ok, msg = admin_approve(tid) if d.startswith("ap:") else admin_block(tid)
                tg_answer_callback(cq.get("id"), msg)
                notify(f"{'✅' if ok else '⚠️'} {tid}: {msg}")
                return
            elif d.startswith("tk:"):
                tid = d.split(":", 1)[1]
                STATE["admin_reply_ticket"] = tid
                tg_answer_callback(cq.get("id"), f"Ответ на #{tid}")
                t_rec = ticket_get(tid)
                q_text = f"\nВопрос: «{t_rec['text']}»" if t_rec else ""
                notify(f"✍️ Напишите ответ на обращение #{tid}:{q_text}\n\n"
                       f"Отправьте команду:\n/reply {tid} <текст>\n"
                       f"или просто напишите текст ответа следующим сообщением.")
                return
            elif d.startswith("cls:"):
                tid = d.split(":", 1)[1]
                ticket_close(tid)
                tg_answer_callback(cq.get("id"), f"#{tid} закрыт")
                notify(f"Обращение #{tid} закрыто.")
                return
        else:
            tg_answer_callback(cq.get("id"), "нет прав")
        return

    msg = upd.get("message") or upd.get("edited_message") or {}
    sender = str((msg.get("from") or {}).get("id") or (msg.get("chat") or {}).get("id"))
    sender_name = (msg.get("from") or {}).get("first_name") or ""
    sender_user = (msg.get("from") or {}).get("username") or ""
    text = (msg.get("text") or "").strip()
    if not text:
        return

    # Быстрый ответ владельца на тикет (если нажал кнопку [Ответить])
    if is_owner(sender) and STATE.get("admin_reply_ticket") and not text.startswith("/"):
        tid = STATE.pop("admin_reply_ticket")
        t_rec = ticket_get(tid)
        if t_rec:
            ticket_reply(tid, text)
            notify_ticket_reply(tid, t_rec["tg_id"], text)
            notify(f"✅ Ответ на обращение #{tid} отправлен пользователю {t_rec.get('user_name') or t_rec.get('tg_id')}.")
        else:
            notify(f"⚠️ Обращение #{tid} не найдено.")
        return

    # ---- /login диалог (STATE-machine) ----
    login_state_key = f"login_state_{sender}"
    ls = STATE.get(login_state_key)
    if ls and not text.startswith("/"):
        step = ls.get("step")
        if step == "await_login":
            STATE[login_state_key]["login"] = text
            STATE[login_state_key]["step"] = "await_pass"
            notify_user(sender, "🔒 Шаг 2 из 2 — введите ваш пароль du.narxoz.kz:\n\n"
                                "⚠️ Отправьте пароль следующим сообщением. "
                                "Сообщение с паролем будет автоматически удалено из STATE после проверки.\n"
                                "Для отмены: /cancel")
            return
        if step == "await_pass":
            nu = ls.get("login", "")
            np = text
            STATE.pop(login_state_key, None)
            notify_user(sender, "⏳ Проверяю данные du.narxoz.kz… (обычно 5-15 сек)")
            try:
                Auth(nu, np, uid=sender).login()
            except ApiError as e:
                bad = e.status in (400, 401, 403, 404)
                if bad:
                    notify_user(sender, "❌ Неверный логин или пароль du.narxoz.kz.\n"
                                        "Проверьте данные и попробуйте ещё раз: /login\n"
                                        "Если не получается — напишите /support в поддержку.")
                else:
                    notify_user(sender, "⚠️ Портал du.narxoz.kz недоступен. Попробуйте через несколько минут: /login")
                return
            except RuntimeError:
                notify_user(sender, "❌ Неверный логин или пароль. Попробуйте ещё раз: /login")
                return
            except Exception:
                notify_user(sender, "⚠️ Ошибка связи. Попробуйте через несколько минут: /login")
                return
            from config import enc
            rec = user_upsert_request(sender, sender_user, sender_name, nu, enc(np))
            drop_user_auth(sender)
            if (rec and rec.get("status") == "approved") or maybe_auto_approve(sender, sender_user):
                notify_user(sender, "Данные верны! Доступ автоматически одобрен.\nОткройте панель: /app")
            else:
                notify_new_request(sender, sender_name, sender_user)
                notify_user(sender, "Данные du.narxoz.kz проверены. Заявка отправлена администратору.\nПроверить статус: /status")
            return

    if not text.startswith("/"):
        return
    cmd = text.split()[0].lstrip("/").split("@")[0].lower()
    arg = text.split(" ", 1)[1].strip() if " " in text else ""

    if cmd in ("start", "app"):
        if cmd == "start":
            notify_user(sender, "Narxoz Stream Bot\nОткройте панель управления кнопкой ниже.\nКоманды: /app, /my, /schedule, /week, /targets, /login, /status, /support, /help")
        send_app_button(sender)
        return

    if cmd in ("login", "register", "signin"):
        rec = user_get(sender)
        if rec and rec.get("status") == "approved":
            notify_user(sender, "Вы уже зарегистрированы и доступ одобрен.\nОткройте панель: /app")
            return
        if rec and rec.get("status") == "blocked":
            notify_user(sender, "Доступ заблокирован. Обратитесь в поддержку: /support")
            return
        login_state_key = f"login_state_{sender}"
        STATE[login_state_key] = {"step": "await_login"}
        notify_user(sender, "Регистрация через du.narxoz.kz\n\nШаг 1 из 2: введите логин du.narxoz.kz (студенческую почту, напр. ivan.petrov@narxoz.kz)\nДля отмены: /cancel")
        return

    if cmd == "cancel":
        login_state_key = f"login_state_{sender}"
        if STATE.pop(login_state_key, None):
            notify_user(sender, "Регистрация отменена.")
        else:
            notify_user(sender, "Нет активного диалога.")
        return

    if cmd in ("support", "ticket", "helpdesk"):
        rec = user_get(sender)
        is_app = bool(is_owner(sender) or (rec and rec["status"] == "approved"))
        cnt = ticket_count(sender)
        if not arg:
            if is_owner(sender):
                notify(tickets_admin_text())
            else:
                notify_user(sender, user_support_text(sender, is_app, cnt))
            return
        if not is_app and cnt >= 3:
            notify_user(sender, "Вы исчерпали лимит обращений в поддержку (3 из 3).\nОжидайте ответа администратора.")
            return
        tid = ticket_create(sender, arg, user_name=sender_name, user_username=sender_user)
        notify_new_ticket(tid, sender, sender_name, sender_user, arg, attempts_count=cnt + 1, is_approved=is_app)
        rem = f"Осталось обращений: {3 - cnt - 1} из 3." if not is_app else "Доступ: активен."
        notify_user(sender, f"Ваше обращение #{tid} отправлено администратору.\n{rem}")
        return

    if cmd in ("my", "mystreams", "streams"):
        rec = user_get(sender)
        is_app = bool(is_owner(sender) or (rec and rec["status"] == "approved"))
        if not is_app:
            notify_user(sender, "Доступ ещё не одобрен администратором.")
            return
        auth = get_auth_for(sender)
        if not auth:
            notify_user(sender, "Сначала войдите в систему: /login или откройте /app")
            return
        try:
            from services import api_my
            items = api_my(auth)
            notify_user(sender, fmt_my_streams(items))
        except Exception as e:
            notify_user(sender, f"Не удалось загрузить данные: {e}")
        return

    if cmd in ("schedule", "today"):
        rec = user_get(sender)
        is_app = bool(is_owner(sender) or (rec and rec["status"] == "approved"))
        if not is_app:
            notify_user(sender, "Доступ ещё не одобрен администратором.")
            return
        auth = get_auth_for(sender)
        if not auth:
            notify_user(sender, "Сначала войдите в систему: /login или откройте /app")
            return
        try:
            from services import api_my
            items = api_my(auth)
            notify_user(sender, fmt_schedule_today(items))
        except Exception as e:
            notify_user(sender, f"Не удалось загрузить расписание: {e}")
        return

    if cmd in ("week", "week_schedule"):
        rec = user_get(sender)
        is_app = bool(is_owner(sender) or (rec and rec["status"] == "approved"))
        if not is_app:
            notify_user(sender, "Доступ ещё не одобрен администратором.")
            return
        auth = get_auth_for(sender)
        if not auth:
            notify_user(sender, "Сначала войдите в систему: /login или откройте /app")
            return
        try:
            from services import api_my
            items = api_my(auth)
            notify_user(sender, fmt_schedule_week(items))
        except Exception as e:
            notify_user(sender, f"Не удалось загрузить расписание: {e}")
        return

    if cmd in ("targets", "watches"):
        rec = user_get(sender)
        is_app = bool(is_owner(sender) or (rec and rec["status"] == "approved"))
        if not is_app:
            notify_user(sender, "Доступ ещё не одобрен администратором.")
            return
        ts = load_targets(sender)
        notify_user(sender, fmt_targets(ts, sender))
        return

    if cmd in ("deltarget", "delete_target", "removetarget"):
        if not arg:
            notify_user(sender, "Использование: /deltarget <код_или_id>\nПример: /deltarget CYB4002-ENG-8")
            return
        ts = load_targets(sender)
        target_to_del = None
        for t in ts:
            if str(t.get("id")) == arg or str(t.get("stream_code", "")).lower() == arg.lower():
                target_to_del = t
                break
        if target_to_del:
            delete_target(sender, target_to_del["id"])
            notify_user(sender, f"🗑 Слежка {target_to_del.get('stream_code') or target_to_del.get('name')} удалена.")
        else:
            notify_user(sender, f"Слежка «{arg}» не найдена. Список активных слежек: /targets")
        return

    if cmd in ("cleartargets", "clear_targets", "deltargets"):
        ts = load_targets(sender)
        if not ts:
            notify_user(sender, "У вас нет активных слежек.")
            return
        for t in ts:
            delete_target(sender, t["id"])
        notify_user(sender, f"🗑 Все слежки ({len(ts)}) успешно удалены.")
        return

    if not is_owner(sender):
        rec = user_get(sender)
        status = rec["status"] if rec else "none"
        if cmd == "status":
            notify_user(sender, user_status_text(sender, status))
        elif cmd == "help":
            notify_user(sender,
                "Команды бота:\n"
                "/app — открыть панель управления (мини-апп)\n"
                "/my — мои записанные предметы, группы и аудитории\n"
                "/schedule — расписание занятий на сегодня\n"
                "/week — расписание на всю неделю (Пн-Сб)\n"
                "/targets — активные слежки и цепочки авто-записи\n"
                "/login — вход / регистрация через du.narxoz.kz\n"
                "/cancel — отмена диалога входа\n"
                "/status — статус доступа и слежек\n"
                "/support <текст> — написать в поддержку\n"
                "/help — список всех команд")
        else:
            send_app_button(sender)
        return

    # ---- команды владельца ----
    if cmd == "status":
        notify(status_text())
    elif cmd == "stats":
        notify(stats_text())
    elif cmd in ("metrics", "server"):
        notify(metrics_text())
    elif cmd == "roles":
        notify(roles_summary_text())
    elif cmd == "role":
        parts = arg.split()
        if len(parts) < 2 or not parts[0].isdigit():
            notify("Использование: /role <tg_id> <role>\nДоступные роли: " + ", ".join(ROLES.keys()))
        else:
            ok, msg = admin_set_role(parts[0], parts[1])
            notify(f"{'✅' if ok else '⚠️'} {msg}")
    elif cmd in ("perm", "setperm"):
        parts = arg.split()
        if len(parts) < 3 or not parts[0].isdigit():
            notify("Использование: /perm <tg_id> <permission_name> <1|0>\nПример: /perm 123456 can_autoreg 1")
        else:
            ok, msg = admin_set_perm(parts[0], parts[1], parts[2] in ("1", "true", "yes", "on"))
            notify(f"{'✅' if ok else '⚠️'} {msg}")
    elif cmd in ("mode", "regmode"):
        m = arg.strip().lower()
        valid = {"reg": "registration", "registration": "registration",
                 "add_drop": "add_drop", "adddrop": "add_drop",
                 "cal": "calendar_only", "calendar": "calendar_only",
                 "maint": "maintenance", "maintenance": "maintenance"}
        if m in valid:
            new_mode = valid[m]
            setting_set("system_mode", new_mode)
            if new_mode == "calendar_only":
                config.REG_CLOSED = True
                setting_set("reg_closed", "1")
            else:
                config.REG_CLOSED = False
                setting_set("reg_closed", "0")
            notify(f"✅ Глобальный режим системы изменен на: {new_mode}")
        else:
            cur_m = setting_get("system_mode", "registration")
            notify(f"Текущий режим системы: {cur_m}\nИспользование: /mode <reg | add_drop | cal | maint>")
    elif cmd in ("audit", "rollbacks"):
        notify(audit_summary_text())
    elif cmd in ("adddrop", "add_drop"):
        cur_m = setting_get("system_mode", "registration")
        ad_eid = setting_get("add_drop_event_type_id", config.ADD_DROP_EVENT_TYPE_ID)
        notify(
            "📚 Статус Add/Drop периода:\n"
            f"• Режим системы: {cur_m}\n"
            f"• Event ID для Add/Drop: {ad_eid}\n"
            f"• Safe Swap (защитный откат): активен ✅\n\n"
            "Переключить режим: /mode add_drop (или /mode reg)"
        )
    elif cmd in ("logs", "log", "journal"):
        lvl = arg.strip().upper()
        if lvl in ("ERR", "ERROR", "ERRORS"):
            lvl = "ERROR"
        elif lvl in ("WARN", "WARNING", "WARNINGS"):
            lvl = "WARNING"
        elif lvl in ("INFO", "SUCCESS"):
            lvl = "INFO"
        else:
            lvl = ""
        items = list(config.RECENT_LOGS)
        if not items:
            log_file = config.LOG_DIR / "auto_bot.log"
            if log_file.exists():
                try:
                    for line in log_file.read_text(encoding="utf-8", errors="ignore").splitlines()[-100:]:
                        parts = line.split(" | ", 2)
                        if len(parts) == 3:
                            items.append({"time": parts[0].strip(), "level": parts[1].strip(), "msg": parts[2].strip()})
                except Exception:
                    pass
        if lvl:
            items = [x for x in items if x.get("level") == lvl]
        if not items:
            notify(f"Журнал логов пуст{f' (по фильтру {lvl})' if lvl else ''}.")
        else:
            last_logs = items[-15:]
            lines = [f"📋 Журнал событий бота ({lvl or 'ВСЕ'}):\nФильтры: /logs error · /logs warn · /logs info\n"]
            for l in last_logs:
                icon = "🚨" if l.get("level") == "ERROR" else ("⚠️" if l.get("level") == "WARNING" else "✅")
                t_str = l.get("time", "").split(" ")[-1] if " " in l.get("time", "") else l.get("time", "")
                lines.append(f"{icon} {t_str} [{l.get('level')}] {l.get('msg')}")
            notify("\n".join(lines))
    elif cmd in ("users", "pending"):
        notify(users_text(only_pending=(cmd == "pending")))
    elif cmd in ("tickets", "tickets_open"):
        notify(tickets_admin_text(status="open" if cmd == "tickets_open" else None))
    elif cmd == "reply":
        parts = arg.split(" ", 1)
        if len(parts) < 2 or not parts[0].isdigit():
            notify("Использование: /reply <id_обращения> <текст ответа>\nНапример: /reply 1 Здравствуйте! Доступ открыт.")
        else:
            tid = int(parts[0])
            reply_text = parts[1].strip()
            t_rec = ticket_get(tid)
            if not t_rec:
                notify(f"Обращение #{tid} не найдено.")
            else:
                ticket_reply(tid, reply_text)
                notify_ticket_reply(tid, t_rec["tg_id"], reply_text)
                notify(f"Ответ на обращение #{tid} отправлен пользователю {t_rec.get('user_name') or t_rec.get('tg_id')}.")
                STATE.pop("admin_reply_ticket", None)
    elif cmd == "broadcast":
        if not arg:
            notify("Использование: /broadcast <текст> или /broadcast:vip <текст>")
        elif arg.startswith("role:"):
            r_part, _, text_part = arg[5:].partition(" ")
            n = broadcast(text_part.strip(), role_filter=r_part.strip().lower())
            notify(f"Рассылка отправлена {n} пользователям роли '{r_part}'.")
        else:
            notify(f"Отправлено {broadcast(arg)} пользователям.")
    elif cmd == "setmax":
        if arg.isdigit():
            setting_set("max_users", arg)
            notify(f"Лимит пользователей установлен: {arg}")
        else:
            notify("Использование: /setmax <N>")
    elif cmd == "add":
        if arg:
            _ok, m = admin_preapprove(arg)
            notify(m)
        else:
            notify("Использование: /add @username — одобрить по нику заранее")
    elif cmd == "approve":
        ok, m = admin_approve(arg) if arg.isdigit() else (False, "укажите ID")
        notify(f"{arg}: {m}")
    elif cmd == "block":
        ok, m = admin_block(arg) if arg.isdigit() else (False, "укажите ID")
        notify(f"{arg}: {m}")
    elif cmd == "help":
        notify(
            "Команды пользователя:\n"
            "/app — открыть панель управления (мини-апп)\n"
            "/my — мои записанные предметы и потоки\n"
            "/schedule — расписание занятий на сегодня\n"
            "/week — расписание на неделю\n"
            "/targets — активные слежки и цепочки\n"
            "/login — вход через du.narxoz.kz\n"
            "/status — статус системы, роли и слежек\n"
            "/support <текст> — написать в поддержку\n\n"
            "Команды администратора:\n"
            "/users — список всех пользователей\n"
            "/pending — заявки на доступ\n"
            "/role <id> <role> — назначить роль (owner/admin/vip/student/support/restricted)\n"
            "/roles — статистика пользователей по ролям\n"
            "/perm <id> <perm> <1|0> — настроить персональные права\n"
            "/mode <reg|add_drop|cal> — режим работы бота\n"
            "/audit — аудит авто-записей и откатов (Safe Rollback)\n"
            "/adddrop — статус Add/Drop и Event ID\n"
            "/approve <id> — одобрить доступ\n"
            "/block <id> — заблокировать\n"
            "/add @username — добавить в вайтлист\n"
            "/tickets — все обращения в поддержку\n"
            "/reply <id> <текст> — ответить пользователю\n"
            "/broadcast <текст> — рассылка всем\n"
            "/setmax <N> — лимит пользователей\n"
            "/stats — статистика проверок\n"
            "/metrics — нагрузка сервера (CPU, RAM, RPS)"
        )
    else:
        notify(f"Неизвестная команда: /{cmd}")



def wait(seconds):
    end = time.time() + seconds
    while True:
        poll_commands()
        remain = end - time.time()
        if remain <= 0:
            return
        time.sleep(min(2.0, remain))
