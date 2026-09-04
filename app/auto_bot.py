"""
NARXOZ AUTO STREAM BOT (browser-free) + Telegram Mini App — МУЛЬТИЮЗЕР
Точка входа: сид дефолтной цели, HTTP-сервер, фоновый мониторинг.

Структура (разделено по слоям):
  config.py   — конфиг/.env, константы, крипто, общий пул, runtime-состояние, утилиты
  db.py       — SQLite + миграции, пользователи, настройки, цели
  metrics.py  — метрики сервера и запросов
  narxoz.py   — HTTP low-level, Auth, кэш, хелперы Narxoz (потоки/расписание)
  notify.py   — Telegram: сообщения, команды, действия админа, статусы
  services.py — бизнес-логика: слежка, обработка целей, конфликты, планировщик, API-данные
  routes.py   — HTTP-обработчик мини-аппа
  auto_bot.py — этот файл: инициализация и главный цикл

Конфиг — из переменных окружения (или .env рядом со скриптом).
"""

import threading
import time
import urllib.error

import json

import config
import notify as notify_mod
from config import (ADMIN_ID, AUTH_FAIL, CHECK_INTERVAL, HTTP_PORT, PASSWORD, STATE,
                    TARGETS_FILE, USER_PAUSE, USERNAME, WEBAPP_URL, _fernet, log)
from db import (backup, count_approved, load_targets, migrate, setting_get, upsert_target,
                users_approved_ids, users_list)
from metrics import request_stats, server_metrics
from narxoz import ApiError, Auth, drop_user_auth, get_auth_for
from notify import (notify, notify_user, set_bot_commands, tg_drain,
                    tg_send_document, _tg_resolve_chat_id, wait)
from routes import start_http_server
from services import (feat_on, prefetch_targets, process_target, reminders_tick,
                      scan_new_streams)


def reminders_loop():
    """Раз в минуту: «через 15 мин пара». Расписание берём из отдельного
    получасового кэша, так что на Narxoz это не добавляет нагрузки."""
    while True:
        time.sleep(60)
        try:
            reminders_tick(monitored_user_ids(), get_auth_for)
        except Exception as e:
            log.warning("reminders_loop: %s", e)


def backup_daily():
    """Ежедневная копия БД в том + файл владельцу в Telegram (офф-сайт копия)."""
    while True:
        time.sleep(86400)
        try:
            path = backup()
            if setting_get("backup_to_tg", "1") != "0" and path:
                tg_send_document(config.OWNER_ID, path.name, path.read_bytes(),
                                 caption="🗄 Ежедневный бэкап БД")
        except Exception as e:
            log.warning("backup_daily: %s", e)


def metrics_hourly():
    while True:
        time.sleep(3600)
        try:
            m = server_metrics()
            log.info("HOURLY cpu=%s%% mem=%s%% load=%s rps60=%.2f",
                     m["cpu_percent"], m["mem_percent"], m["load"], request_stats()["rps60"])
            if (m["cpu_percent"] or 0) > 85 or (m["mem_percent"] or 0) > 85:
                notify(
                    "⚠️ ВЫСОКАЯ НАГРУЗКА\n"
                    "─" * 28 + "\n"
                    f"🧠 CPU: {m['cpu_percent']}%\n"
                    f"💾 RAM: {m['mem_percent']}%\n"
                    f"⚙️ Load: {m['load']}\n"
                    "─" * 28 + "\n"
                    "RPS(60s): " + f"{request_stats()['rps60']:.2f}"
                )
        except Exception as e:
            log.warning("metrics_hourly: %s", e)





# ============================================================
# MAIN LOOP
# ============================================================

def monitored_user_ids():
    ids = []
    if config.OWNER_ID:
        ids.append(int(config.OWNER_ID))
    for uid in users_approved_ids():
        if uid not in ids:
            ids.append(uid)
    
    # Сортируем: сначала Владелец, Админы, VIP и пользователи с fast_check, затем обычные студенты
    from services import get_user_role, get_user_permissions
    def priority_key(uid):
        role = get_user_role(uid)
        perms = get_user_permissions(uid)
        is_fast = perms.get("fast_check", False)
        if role == "owner":
            return (0, 0)
        elif role == "admin":
            return (1, 0)
        elif role == "vip" or is_fast:
            return (2, 0)
        elif role == "support":
            return (3, 0)
        elif role == "restricted":
            return (5, 0)
        return (4, 0) # student
        
    return sorted(ids, key=priority_key)


def main():
    if not USERNAME or not PASSWORD:
        raise SystemExit("Заполни NARXOZ_USERNAME и NARXOZ_PASSWORD (в .env).")

    STATE["start_time"] = time.time()
    migrate()
    log.info("=" * 70)
    log.info("NARXOZ AUTO STREAM BOT + Mini App (мультиюзер)")
    log.info("WEBAPP_URL=%s | HTTP_PORT=%d | шифрование=%s",
             WEBAPP_URL or "(нет)", HTTP_PORT, "on" if _fernet else "OFF")
    log.info("=" * 70)

    _tg_resolve_chat_id()
    tg_drain()
    config.OWNER_ID = ADMIN_ID or (notify_mod._tg_chat_id
                                   if str(notify_mod._tg_chat_id).lstrip("-").isdigit() else None)

    config.AUTH = Auth(USERNAME, PASSWORD, uid=str(config.OWNER_ID or "owner"))
    config.AUTH.login()
    set_bot_commands()
    start_http_server()
    threading.Thread(target=metrics_hourly, daemon=True).start()
    threading.Thread(target=reminders_loop, daemon=True).start()
    threading.Thread(target=backup_daily, daemon=True).start()

    approved_now = count_approved()
    users_total = len(users_list())
    notify(
        "Бот запущен\n"
        f"Порт: {HTTP_PORT} | Мини-апп: {'OK' if WEBAPP_URL else 'нет'} | Шифр: {'ON' if _fernet else 'OFF'}\n"
        f"Пользователи: {approved_now} одобрено из {users_total}\n\n"
        "Команды пользователей:\n"
        "/app — веб-панель (расписание, потоки, планировщик, цели, add/drop)\n"
        "/my — мои записанные предметы, группы, преподаватели и аудитории\n"
        "/schedule — расписание занятий на сегодня\n"
        "/week — расписание на всю неделю\n"
        "/targets — активные слежки и цепочки авто-записи\n"
        "/login — регистрация через du.narxoz.kz\n"
        "/status — статус доступа и слежек\n"
        "/support <текст> — написать в поддержку\n"
        "/help — справка по всем командам\n\n"
        "Команды администратора:\n"
        "/role <id> <роль> — назначить роль (owner, admin, support, vip, student, restricted)\n"
        "/perm <id> <perm>=1/0 — точечные права\n"
        "/mode <registration|add_drop|calendar_only|maintenance> — режим системы\n"
        "/audit — журнал безопасных действий\n"
        "/users — список всех пользователей\n"
        "/pending — заявки, ожидающие одобрения\n"
        "/approve <id> — одобрить пользователя\n"
        "/block <id> — заблокировать пользователя\n"
        "/add @username — добавить в вайтлист\n"
        "/tickets — все обращения в поддержку\n"
        "/reply <id> <текст> — ответить на тикет\n"
        "/broadcast [role:<role>] <текст> — рассылка с таргетингом\n"
        "/setmax <N> — лимит пользователей\n"
        "/status — статус системы и слежек\n"
        "/stats — статистика проверок\n"
        "/metrics — нагрузка сервера (CPU, RAM, RPS)"
    )

    while True:
        STATE["checks"] += 1
        check = STATE["checks"]
        try:
            sys_mode = setting_get("system_mode", "registration")
            if sys_mode == "maintenance":
                wait(CHECK_INTERVAL * 2)
                continue
            
            closed = (setting_get("reg_closed", "0") == "1") or (sys_mode == "calendar_only")
            if closed != config.REG_CLOSED:
                config.REG_CLOSED = closed
                log.info("Режим: %s (mode=%s)", "КАЛЕНДАРЬ (Narxoz не опрашиваем)" if closed
                         else "слежка за потоками включена", sys_mode)
            if closed:
                wait(CHECK_INTERVAL * 3)   # регистрация закрыта — ни одного запроса к Narxoz
                continue
            active = 0
            uids = [u for u in monitored_user_ids() if AUTH_FAIL.get(u, (0, 0))[0] < time.time()]
            for idx, uid in enumerate(uids):
                if not feat_on(uid, "active"):
                    continue           # опрос этого юзера выключен админом
                auth = get_auth_for(uid)
                if not auth:
                    continue
                try:
                    targets = ([t for t in load_targets(uid) if t.get("enabled")]
                               if feat_on(uid, "watch") else [])
                    prefetch_targets(auth, targets)   # свежие потоки по всем целям за 1 раунд I/O
                    for t in targets:
                        process_target(auth, uid, t)
                    scan_new_streams(auth, uid)   # уведомления о новых потоках по всем предметам
                    active += len(targets)
                    AUTH_FAIL.pop(uid, None)       # успех — сбрасываем кулдаун
                except ApiError as e:
                    if e.status in (400, 401, 403):
                        # неверные креды -> кулдаун 15 мин, чтобы не долбить логинами и не палить IP
                        first = uid not in AUTH_FAIL
                        AUTH_FAIL[uid] = (time.time() + 900, True)
                        drop_user_auth(uid)
                        if first:
                            notify_user(uid,
                                "⚠️ ОШИБКА АУТЕНТИФИКАЦИИ\n"
                                "─" * 28 + "\n"
                                "Не удалось войти в Narxoz.\n"
                                "Логин или пароль du.narxoz.kz\n"
                                "устарел или изменился.\n\n"
                                "🔄 Обновите данные: /app\n"
                                "(вкладка «Профиль»)\n"
                                "⏸ Пауза 15 мин."
                            )
                        log.warning("[user %s] auth fail %s -> кулдаун 15м", uid, e.status)
                    else:
                        log.warning("[user %s] сервер: %s", uid, str(e)[:120])
                except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                    log.warning("[user %s] сеть: %s", uid, str(e)[:120])
                except Exception as e:
                    log.exception("[user %s] ошибка: %s", uid, e)
                if USER_PAUSE and idx < len(uids) - 1:
                    time.sleep(USER_PAUSE)
            STATE["consec_errors"] = 0
            STATE["last_check_time"] = time.time()
            if active:
                log.info("CHECK #%d | активных целей: %d", check, active)
            wait(CHECK_INTERVAL)
        except KeyboardInterrupt:
            raise
        except Exception as e:
            STATE["errors_total"] += 1
            STATE["consec_errors"] += 1
            STATE["last_error"] = f"{type(e).__name__}: {str(e)[:120]}"
            backoff = min(CHECK_INTERVAL * max(STATE["consec_errors"], 1), 60)
            log.exception("CHECK #%d цикл упал: %s — повтор через %ds", check, e, int(backoff))
            wait(backoff)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log.info("Остановлено (Ctrl+C).")
        try:
            notify(
                "🛑 БОТ ОСТАНОВЛЕН\n"
                "─" * 28 + "\n"
                "Бот выключен вручную (Ctrl+C)."
            )
        except Exception:
            pass
    except Exception as e:
        log.exception("Критическая ошибка: %s", e)
        notify(
            "🚨 КРИТИЧЕСКАЯ ОШИБКА\n"
            "─" * 28 + "\n"
            f"{type(e).__name__}: {str(e)[:200]}"
        )
