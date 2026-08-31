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
from config import (MAX_USERS_DEFAULT, STATE, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID,
                    WEBAPP_URL, fmt_dur, log, stkey)
from db import (count_approved, load_targets, setting_get, setting_set, ticket_close,
                ticket_count, ticket_create, ticket_get, ticket_open_count,
                ticket_reply, tickets_all, tickets_user, user_get,
                user_set_status, user_upsert_request, users_approved_ids, users_list)
from narxoz import ApiError, Auth, _request, drop_user_auth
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
    """Регистрирует меню команд в самом боте (кнопка Menu / '/')."""
    if not TELEGRAM_BOT_TOKEN:
        return
    common = [
        {"command": "app", "description": "Открыть панель: расписание, потоки, планировщик"},
        {"command": "status", "description": "Мой статус и слежки"},
        {"command": "support", "description": "Служба поддержки / вопрос админу"},
        {"command": "help", "description": "Помощь"},
    ]
    tg_post("setMyCommands", {"commands": common})
    if config.OWNER_ID:
        owner = common + [
            {"command": "tickets", "description": "Обращения в поддержку"},
            {"command": "reply", "description": "Ответить на обращение: /reply <id> <текст>"},
            {"command": "users", "description": "Список пользователей"},
            {"command": "pending", "description": "Заявки на доступ"},
            {"command": "add", "description": "Одобрить по @username заранее"},
            {"command": "metrics", "description": "Мониторинг: сервер, RPS, запросы"},
            {"command": "broadcast", "description": "Рассылка всем"},
            {"command": "setmax", "description": "Лимит пользователей"},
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
    payload = {
        "chat_id": str(config.OWNER_ID),
        "text": f"Запрос доступа:\n• Имя: {name or '—'}\n• Telegram: @{username or '—'}\n• ID: {tg_id}",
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
    st_info = "● Одобрен" if is_approved else f"⏳ Не одобрен (попытка {attempts_count}/3)"
    payload = {
        "chat_id": str(config.OWNER_ID),
        "text": f"💬 Новое обращение в поддержку (#{ticket_id}):\n"
                f"• От: {name or '—'} (@{username or '—'}) [ID: {tg_id}]\n"
                f"• Статус: {st_info}\n"
                f"• Текст:\n{text}\n\n"
                f"Для ответа отправьте:\n/reply {ticket_id} <текст ответа>",
        "reply_markup": {"inline_keyboard": [[
            {"text": f"💬 Ответить #{ticket_id}", "callback_data": f"tk:{ticket_id}"},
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
    msg = f"💬 Ответ поддержки на обращение #{ticket_id}:\n\n{reply_text}\n\n" \
          f"Вы также можете просмотреть историю в мини-аппе (/app)."
    notify_user(tg_id, msg, dedup=False)


def tickets_admin_text(status=None):
    ts = tickets_all(status=status, limit=15)
    if not ts:
        return "Обращений в поддержку пока нет." if not status else f"Обращений со статусом '{status}' нет."
    open_cnt = ticket_open_count()
    lines = [f"Обращения в поддержку (всего {len(ts)}, ожидают ответа: {open_cnt}):\n"]
    for t in ts:
        st_mark = "⏳" if t["status"] == "open" else ("✅" if t["status"] == "replied" else "✕")
        uname = f"@{t['user_username']}" if t.get("user_username") else (t.get("user_name") or str(t["tg_id"]))
        lines.append(f"{st_mark} #{t['id']} · {uname} [ID: {t['tg_id']}]:\n«{t['text'][:80]}»")
        if t.get("reply"):
            lines.append(f"  ↳ Ответ: «{t['reply'][:80]}»")
        lines.append("")
    lines.append("Для ответа отправьте: /reply <id> <текст>")
    return "\n".join(lines).strip()


def user_support_text(tg_id, is_approved, count):
    ts = tickets_user(tg_id, limit=5)
    lines = ["💬 СЛУЖБА ПОДДЕРЖКИ\n"]
    if is_approved:
        lines.append("Статус доступа: активен (обращения без ограничений).")
    else:
        rem = max(0, 3 - count)
        lines.append(f"Использовано обращений: {count}/3 (осталось: {rem}).")
    lines.append("\nЧтобы отправить вопрос или сообщить о проблеме:\n/support <ваш текст>\n")
    if ts:
        lines.append("Ваши последние обращения:")
        for t in ts:
            st = "⏳ На рассмотрении" if t["status"] == "open" else ("✅ Ответ получен" if t["status"] == "replied" else "✕ Закрыто")
            lines.append(f"• #{t['id']} [{st}]: {t['text'][:60]}")
            if t.get("reply"):
                lines.append(f"  ↳ Ответ админа: {t['reply']}")
    lines.append("\nВы также можете открыть поддержку в панели /app.")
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
    notify_user(tg_id, "Доступ одобрен! Открой мини-апп заново (/start).")
    return True, "одобрен"


def admin_block(tg_id):
    if not user_get(tg_id):
        return False, "нет такого юзера"
    user_set_status(tg_id, "blocked")
    drop_user_auth(tg_id)
    notify_user(tg_id, "Доступ заблокирован.")
    return True, "заблокирован"


def broadcast(text):
    ids = set(users_approved_ids())
    if config.OWNER_ID:
        ids.add(int(config.OWNER_ID))
    for uid in ids:
        notify_user(uid, f"[Объявление]\n{text}", dedup=False)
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
    # если такой юзер уже писал боту (pending) — одобряем сразу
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
    lines = [f"Пользователи ({len(us)}):"]
    for u in us:
        who = u.get("name") or u.get("username") or u["tg_id"]
        st_mark = "●" if u["status"] == "approved" else ("⏳" if u["status"] == "pending" else "✕")
        lines.append(f"{st_mark} {u['status']} · {who} · ID {u['tg_id']}")
    return "\n".join(lines)


def status_text():
    up = time.time() - STATE["start_time"]
    lines = [
        "СТАТУС СИСТЕМЫ",
        f"• Аптайм: {fmt_dur(up)} | проверок: {STATE['checks']}",
        f"• Пользователи: {count_approved()} / {setting_get('max_users', MAX_USERS_DEFAULT)}",
        f"• Ошибки: {STATE['errors_total']} (подряд: {STATE['consec_errors']})",
        "",
        "СЛЕЖКИ И ЦЕПОЧКИ:",
    ]
    for t in load_targets(config.OWNER_ID or 0):
        mark = "●" if t.get("enabled") else "○"
        mode = "авто" if t.get("auto_register") else "уведомл"
        chain_len = len(t.get("chain") or [])
        chain_info = f" (цепочка: {chain_len + 1})" if chain_len else ""
        st = STATE["target_status"].get(stkey(config.OWNER_ID, t.get("id")), "—")
        lines.append(f"{mark} {t.get('stream_code') or t.get('name')}{chain_info} [{mode}] — {st}")
    if STATE["last_error"]:
        lines.append(f"\nПосл. ошибка: {STATE['last_error']}")
    return "\n".join(lines)


def stats_text():
    up = time.time() - STATE["start_time"]
    rate = STATE["checks"] / (up / 60) if up > 0 else 0
    return "\n".join([
        "АНАЛИТИКА",
        f"• Проверок: {STATE['checks']} (темп: {rate:.1f}/мин)",
        f"• Пользователи: всего {len(users_list())}, одобрено {count_approved()}",
        f"• Ошибок: {STATE['errors_total']} (подряд: {STATE['consec_errors']})",
        f"• Аптайм: {fmt_dur(up)}",
    ])


def user_status_text(tg_id, status):
    """Короткий статус для обычного юзера (без сети)."""
    if status != "approved":
        return {
            "pending": "Заявка на рассмотрении — ожидайте одобрения доступа.",
            "blocked": "Доступ заблокирован.",
            "none": "Нет доступа. Откройте /app и отправьте заявку на вход.",
        }.get(status, "—")
    ts = load_targets(tg_id)
    if not ts:
        return "Доступ активен. Активных слежек нет — добавьте нужные потоки в /app (вкладка «Предметы»)."
    lines = ["Ваши активные слежки и цепочки:"]
    for t in ts:
        mark = "●" if t.get("enabled") else "○"
        mode = "авто" if t.get("auto_register") else "уведомл"
        chain_len = len(t.get("chain") or [])
        chain_info = f" (цепочка из {chain_len + 1})" if chain_len else ""
        st = STATE["target_status"].get(stkey(tg_id, t.get("id")), "—")
        lines.append(f"{mark} {t.get('stream_code') or t.get('name')}{chain_info} [{mode}] — {st}")
    return "\n".join(lines)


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
                notify_user(sender, "✅ Данные верны! Доступ автоматически одобрен.\n"
                                    "Откройте панель: /app")
            else:
                notify_new_request(sender, sender_name, sender_user)
                notify_user(sender, "✅ Данные du.narxoz.kz проверены! Заявка отправлена администратору.\n"
                                    "Как только доступ будет одобрен — придёт уведомление.\n"
                                    "Чтобы проверить статус: /status")
            return

    if not text.startswith("/"):
        return
    cmd = text.split()[0].lstrip("/").split("@")[0].lower()
    arg = text.split(" ", 1)[1].strip() if " " in text else ""

    if cmd in ("start", "app"):
        if cmd == "start":
            notify_user(sender, "Narxoz Stream Bot\n"
                                "Откройте панель управления кнопкой ниже.\n"
                                "Команды: /app, /login, /status, /support, /help")
        send_app_button(sender)
        return

    if cmd in ("login", "register", "signin"):
        rec = user_get(sender)
        if rec and rec.get("status") == "approved":
            notify_user(sender, "✅ Вы уже зарегистрированы и доступ одобрен.\n"
                                "Откройте панель: /app")
            return
        if rec and rec.get("status") == "blocked":
            notify_user(sender, "❌ Доступ заблокирован. Обратитесь к администратору: /support")
            return
        login_state_key = f"login_state_{sender}"
        STATE[login_state_key] = {"step": "await_login"}
        notify_user(sender, "🔐 Регистрация через du.narxoz.kz\n\n"
                            "Шаг 1 из 2 — введите логин du.narxoz.kz (вашу студенческую почту):\n\n"
                            "📌 Пример: ivan.petrov@narxoz.kz\n\n"
                            "Для отмены: /cancel")
        return

    if cmd == "cancel":
        login_state_key = f"login_state_{sender}"
        if STATE.pop(login_state_key, None):
            notify_user(sender, "❌ Регистрация отменена.")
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
        # Создание тикета
        if not is_app and cnt >= 3:
            notify_user(sender, "⚠️ Вы исчерпали лимит обращений в поддержку (3 из 3).\n"
                                "Ожидайте ответа администратора или одобрения заявки.")
            return
        tid = ticket_create(sender, arg, user_name=sender_name, user_username=sender_user)
        notify_new_ticket(tid, sender, sender_name, sender_user, arg, attempts_count=cnt + 1, is_approved=is_app)
        rem = f"Осталось обращений: {3 - cnt - 1} из 3." if not is_app else "Доступ: активен (без ограничений)."
        notify_user(sender, f"✅ Ваше обращение #{tid} отправлено администратору!\n{rem}\n"
                            f"Когда администратор ответит, вы получите уведомление здесь и в мини-аппе.")
        return

    if not is_owner(sender):
        rec = user_get(sender)
        status = rec["status"] if rec else "none"
        if cmd == "status":
            notify_user(sender, user_status_text(sender, status))
        elif cmd == "help":
            notify_user(sender,
                "СПРАВКА И ВОЗМОЖНОСТИ\n"
                "/app — открыть панель управления:\n\n"
                "• Предметы и цепочки — выбор потоков, ручная запись и цепочки приоритетов (#1 → #2 → #3). "
                "Бот запишет на лучший свободный поток и автоматически переведет на более приоритетный при освобождении.\n"
                "• Расписание — интерактивный календарь и список занятий с аудиториями и преподавателями.\n"
                "• Планировщик — автоматический расчет расписания под работу или учёбу без окон.\n"
                "• Цели — управление активными слежками и цепочками (авто-запись / уведомления).\n"
                "• Поддержка — отправьте /support <вопрос> для связи с администратором.\n\n"
                "Команды: /app, /login, /status, /support, /help\n"
                + ("Доступ: активен" if status == "approved"
                   else "Доступ: зарегистрируйтесь через /login (логин и пароль du.narxoz.kz) или /app."))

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
                notify(f"⚠️ Обращение #{tid} не найдено.")
            else:
                ticket_reply(tid, reply_text)
                notify_ticket_reply(tid, t_rec["tg_id"], reply_text)
                notify(f"✅ Ответ на обращение #{tid} отправлен пользователю {t_rec.get('user_name') or t_rec.get('tg_id')}.")
                STATE.pop("admin_reply_ticket", None)
    elif cmd == "broadcast":
        notify(f"Отправлено {broadcast(arg)} пользователям." if arg else "Использование: /broadcast <текст>")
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
        notify("Команды владельца:\n/app — панель управления\n/status — статус системы и слежек\n"
               "/stats — статистика проверок\n/metrics — метрики сервера и запросов\n"
               "/tickets — обращения в поддержку\n/reply <id> <текст> — ответить пользователю\n"
               "/users — список пользователей\n/pending — заявки на доступ\n"
               "/add @username — вайтлист по нику\n/approve <id> — одобрить заявку\n"
               "/block <id> — заблокировать\n/broadcast <текст> — рассылка\n/setmax <N> — лимит юзеров")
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
