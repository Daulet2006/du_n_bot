"""
NARXOZ AUTO STREAM BOT (browser-free)

Полностью автоматический бот:
  - логинится по логину/паролю через API (без браузера);
  - сам обновляет токен при истечении срока / 401;
  - находит нужный поток (код + препод + день + время + аудитория);
  - как только появляется место -> снимается с текущего потока и
    сразу регистрируется на целевой;
  - при неудаче пытается вернуться в старый поток (чтобы не остаться без записи);
  - шлёт уведомления в Telegram: когда нашёл цель и по итогу регистрации;
  - подробное логирование в logs/auto_bot.log.

Конфиг берётся из переменных окружения (или из файла .env рядом со скриптом).
"""

import base64
import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# ============================================================
# .env + CONFIG
# ============================================================

BASE_DIR = Path(__file__).resolve().parent


def load_dotenv(path: Path):
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


load_dotenv(BASE_DIR / ".env")


def env(name, default=None):
    value = os.environ.get(name)
    return value if value not in (None, "") else default


BASE_URL = env("NARXOZ_BASE_URL", "https://du.narxoz.kz")

USERNAME = env("NARXOZ_USERNAME")
PASSWORD = env("NARXOZ_PASSWORD")

TELEGRAM_BOT_TOKEN = env("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = env("TELEGRAM_CHAT_ID", "@dake_ku")

# --- TARGET (что ищем) ---
TARGET_SUBJECT = env("TARGET_SUBJECT", "Модели аутентификации и безопасности")
TARGET_CODE = env("TARGET_CODE", "CYB4002-ENG-8")
TARGET_TEACHER = env("TARGET_TEACHER", "Абдуллаев Алишер Анварулы")
TARGET_DAY = env("TARGET_DAY", "SATURDAY")  # день недели цели (API: SATURDAY)
TARGET_TIMES = env("TARGET_TIMES", "11:00-12:15,12:30-13:45")
TARGET_ROOM = env("TARGET_ROOM", "503")
TARGET_BUILDING = env("TARGET_BUILDING", "Главный учебный корпус")

# systemCalendarEventType для register (тип занятия). Из перехвата — стабилен.
# ponytail: константа (сработала в capture), env-override если поменяется.
SYSTEM_CALENDAR_EVENT_TYPE_ID = env(
    "SYSTEM_CALENDAR_EVENT_TYPE_ID", "e9de64d5-9cc2-4d52-9c2f-5aaf3b54ab22"
)

CHECK_INTERVAL = float(env("CHECK_INTERVAL", "10"))
HTTP_TIMEOUT = float(env("HTTP_TIMEOUT", "20"))

LOG_DIR = BASE_DIR / "logs"
try:
    LOG_DIR.mkdir(exist_ok=True)
except OSError:
    pass

# ============================================================
# LOGGING
# ============================================================

_handlers = [logging.StreamHandler(sys.stdout)]
try:
    # Файловый лог — best-effort: в distroless том может быть недоступен для записи.
    _handlers.append(logging.FileHandler(LOG_DIR / "auto_bot.log", encoding="utf-8"))
except OSError:
    pass

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    handlers=_handlers,
)
log = logging.getLogger("narxoz")
if len(_handlers) == 1:
    log.warning("Файловый лог недоступен (нет прав на %s) — только stdout.", LOG_DIR)


# ============================================================
# HTTP (stdlib, no deps)
# ============================================================

class ApiError(Exception):
    def __init__(self, status, body):
        super().__init__(f"HTTP {status}: {body[:300]}")
        self.status = status
        self.body = body


def _request(method, url, token=None, json_body=None):
    data = None
    headers = {
        "Accept": "application/json, text/plain, */*",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) narxoz-auto-bot",
        "Origin": BASE_URL,
        "Referer": BASE_URL + "/",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif method in ("POST", "PUT"):
        headers["Content-Length"] = "0"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            body = resp.read().decode("utf-8", "replace")
            return resp.status, body
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        return e.code, body


def api_json(method, url, token=None, json_body=None):
    status, body = _request(method, url, token, json_body)
    if status == 401:
        raise ApiError(401, body)
    if not (200 <= status < 300):
        raise ApiError(status, body)
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        return None


# ============================================================
# AUTH (login + auto refresh)
# ============================================================

class Auth:
    def __init__(self, username, password):
        self.username = username
        self.password = password
        self.token = None
        self.exp = 0

    def _decode_exp(self, token):
        try:
            payload = token.split(".")[1]
            payload += "=" * (-len(payload) % 4)
            data = json.loads(base64.urlsafe_b64decode(payload))
            return int(data.get("exp", 0))
        except Exception:
            return 0

    def login(self):
        log.info("Логин: %s", self.username)
        status, body = _request(
            "POST",
            f"{BASE_URL}/api/auth/sign-in",
            json_body={"username": self.username, "password": self.password},
        )
        if not (200 <= status < 300):
            raise RuntimeError(f"Login failed HTTP {status}: {body[:300]}")
        token = json.loads(body).get("accessToken")
        if not token:
            raise RuntimeError("Login: accessToken отсутствует в ответе")
        self.token = token
        self.exp = self._decode_exp(token)
        left = self.exp - time.time() if self.exp else 0
        log.info("Логин OK. Токен действителен ещё ~%d сек", left)
        return token

    def valid_token(self):
        """Возвращает валидный токен, при необходимости перелогинивается."""
        if not self.token or (self.exp and time.time() > self.exp - 60):
            self.login()
        return self.token

    def call(self, method, url, json_body=None):
        """API-вызов с авто-перелогином на истёкшем токене / 401."""
        token = self.valid_token()
        try:
            return api_json(method, url, token, json_body)
        except ApiError as e:
            if e.status == 401:
                log.warning("401 -> перелогин")
                self.login()
                return api_json(method, url, self.token, json_body)
            raise


# ============================================================
# TELEGRAM
# ============================================================

_tg_chat_id = TELEGRAM_CHAT_ID


def _tg_resolve_chat_id():
    """Если chat_id задан как @username — пытаемся найти числовой id через getUpdates."""
    global _tg_chat_id
    if not TELEGRAM_BOT_TOKEN or not _tg_chat_id or not str(_tg_chat_id).startswith("@"):
        return
    want = str(_tg_chat_id).lstrip("@").lower()
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates"
        status, body = _request("GET", url)
        data = json.loads(body)
        for upd in reversed(data.get("result", [])):
            chat = (upd.get("message") or upd.get("edited_message") or {}).get("chat", {})
            if str(chat.get("username", "")).lower() == want:
                _tg_chat_id = str(chat["id"])
                log.info("Telegram chat_id для @%s -> %s", want, _tg_chat_id)
                return
        log.warning(
            "Не нашёл числовой chat_id для %s. Пусть @%s напишет боту /start.",
            TELEGRAM_CHAT_ID, want,
        )
    except Exception as e:
        log.warning("getUpdates ошибка: %s", e)


def notify(text):
    log.info("TG: %s", text.replace("\n", " | "))
    if not TELEGRAM_BOT_TOKEN or not _tg_chat_id:
        log.warning("Telegram не настроен (нет TOKEN/CHAT_ID) — пропускаю отправку.")
        return
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        payload = {"chat_id": _tg_chat_id, "text": text, "disable_web_page_preview": True}
        status, body = _request("POST", url, json_body=payload)
        if not (200 <= status < 300):
            log.warning("Telegram send HTTP %s: %s", status, body[:200])
    except Exception as e:
        log.warning("Telegram send ошибка: %s", e)


# ============================================================
# RUNTIME STATE + TELEGRAM CONTROL (/status /stats /help)
# ============================================================

STATE = {
    "start_time": time.time(),
    "checks": 0,
    "errors_total": 0,
    "consec_errors": 0,
    "last_seats": (0, 0, 0),   # (students, capacity, free)
    "best_free": 0,            # максимум свободных мест за сессию
    "last_check_time": 0,
    "last_error": "",
    "current_stream_code": None,
    "tg_offset": 0,            # для getUpdates
}


def fmt_dur(sec):
    sec = int(sec)
    h, m, s = sec // 3600, (sec % 3600) // 60, sec % 60
    if h:
        return f"{h}ч {m}м"
    if m:
        return f"{m}м {s}с"
    return f"{s}с"


def status_text():
    up = time.time() - STATE["start_time"]
    st, cap, free = STATE["last_seats"]
    lines = [
        "📊 СТАТУС",
        f"Цель: {TARGET_CODE} ({TARGET_TEACHER})",
        f"{TARGET_DAY} {TARGET_TIMES}, ауд.{TARGET_ROOM}",
        f"Текущий поток: {STATE.get('current_stream_code')}",
        f"Места: {st}/{cap} (свободно {free})",
        f"Проверок: {STATE['checks']} | интервал {CHECK_INTERVAL:g}с",
        f"Ошибок: {STATE['errors_total']} (подряд {STATE['consec_errors']})",
        f"Аптайм: {fmt_dur(up)}",
    ]
    if STATE["last_check_time"]:
        ago = int(time.time() - STATE["last_check_time"])
        lines.append(f"Посл. проверка: {ago}с назад")
    if STATE["last_error"]:
        lines.append(f"Посл. ошибка: {STATE['last_error']}")
    return "\n".join(lines)


def stats_text():
    up = time.time() - STATE["start_time"]
    rate = STATE["checks"] / (up / 60) if up > 0 else 0
    return "\n".join([
        "📈 АНАЛИТИКА",
        f"Всего проверок: {STATE['checks']}",
        f"Темп: {rate:.1f}/мин",
        f"Макс. свободно за сессию: {STATE['best_free']}",
        f"Всего ошибок: {STATE['errors_total']} (подряд {STATE['consec_errors']})",
        f"Аптайм: {fmt_dur(up)}",
    ])


def tg_api(method, **params):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    _, body = _request("GET", url)
    return json.loads(body)


def tg_drain():
    """Пропускаем старые апдейты при старте, чтобы не отвечать на устаревшие команды."""
    if not TELEGRAM_BOT_TOKEN:
        return
    try:
        res = tg_api("getUpdates", offset=-1, timeout=0).get("result", [])
        if res:
            STATE["tg_offset"] = res[-1]["update_id"] + 1
    except Exception as e:
        log.warning("tg_drain: %s", e)


def poll_commands():
    """Читает команды из Telegram и отвечает. Отвечает только владельцу chat_id."""
    if not TELEGRAM_BOT_TOKEN:
        return
    try:
        data = tg_api("getUpdates", offset=STATE["tg_offset"], timeout=0)
    except Exception as e:
        log.debug("getUpdates: %s", e)
        return
    for upd in data.get("result", []):
        STATE["tg_offset"] = upd["update_id"] + 1
        msg = upd.get("message") or upd.get("edited_message") or {}
        chat = msg.get("chat") or {}
        text = (msg.get("text") or "").strip()
        if not text.startswith("/"):
            continue
        if _tg_chat_id and str(chat.get("id")) != str(_tg_chat_id):
            log.warning("Игнорирую команду от чужого chat_id=%s", chat.get("id"))
            continue
        cmd = text.split()[0].lstrip("/").split("@")[0].lower()
        if cmd in ("status", "start"):
            notify(status_text())
        elif cmd == "stats":
            notify(stats_text())
        elif cmd == "help":
            notify("Команды:\n/status — статус и места\n/stats — аналитика\n/help — помощь")
        else:
            notify(f"Неизвестная команда: /{cmd}\n/help — список")


def wait(seconds):
    """Ждём seconds, но во время ожидания опрашиваем команды Telegram (отклик ~2с)."""
    end = time.time() + seconds
    while True:
        poll_commands()
        remain = end - time.time()
        if remain <= 0:
            return
        time.sleep(min(2.0, remain))


# ============================================================
# DISCOVERY (curriculum + subject params)
# ============================================================

def norm(s):
    if s is None:
        return ""
    return re.sub(r"\s+", " ", str(s).replace(" ", " ")).strip().lower()


def discover(auth):
    """Находит целевой предмет и возвращает параметры для мониторинга."""
    curriculums = auth.call("GET", f"{BASE_URL}/api/individual-curriculums")
    want_subj = norm(TARGET_SUBJECT)

    for cur in curriculums:
        cid = cur["id"]
        subjects = auth.call(
            "GET", f"{BASE_URL}/api/individual-curriculums/{cid}/subjects"
        )
        for row in subjects:
            subj = row.get("subject") or {}
            name = subj.get("nameRu") or subj.get("nameEn") or subj.get("nameKz") or ""
            if want_subj and want_subj not in norm(name):
                continue
            params = {
                "curriculum_id": cid,
                "individual_curriculum_subject_id": row["id"],
                "subject_id": row["subjectId"],
                "study_years_id": row["studyYearsId"],
                "period": row.get("studyPeriod") or 1,
                "current_stream_id": row.get("academicStreamId"),
                "current_stream_code": (row.get("academicStream") or {}).get("code"),
                "subject_name": name,
            }
            log.info("Найден предмет: %s", name)
            log.info("  curriculumId=%s", params["curriculum_id"])
            log.info("  subjectId=%s period=%s", params["subject_id"], params["period"])
            log.info(
                "  текущий поток: %s (%s)",
                params["current_stream_code"], params["current_stream_id"],
            )
            return params

    raise RuntimeError(f"Предмет '{TARGET_SUBJECT}' не найден в учебных планах.")


# ============================================================
# STREAM MATCHING
# ============================================================

def teacher_name(stream):
    for staff in stream.get("academicStreamStaffs") or []:
        ui = (staff.get("user") or {}).get("userInfo") or {}
        parts = [ui.get("lastName"), ui.get("firstName"), ui.get("middleName")]
        name = " ".join(p for p in parts if p)
        if name:
            return name
    return ""


def schedule_slots(stream):
    """[(DAY, 'HH:MM-HH:MM', room, building), ...]"""
    slots = []
    for sc in stream.get("schedules") or []:
        cfg = sc.get("config") or {}
        day = str(cfg.get("dayOfWeek") or "").upper()
        start = str(cfg.get("startTime") or "")[:5]
        end = str(cfg.get("endTime") or "")[:5]
        cls = sc.get("classroom") or {}
        room = cls.get("nameRu") or cls.get("nameEn") or ""
        bld = (cls.get("building") or {}).get("nameRu") or ""
        slots.append((day, f"{start}-{end}", str(room), str(bld)))
    return slots


def stream_seats(stream):
    students = len(stream.get("students") or [])
    capacity = stream.get("capacity") or 0
    return students, capacity, max(capacity - students, 0)


def matches_target(stream):
    if norm(stream.get("code")) != norm(TARGET_CODE):
        return False
    # препод: все токены цели должны встретиться в имени препода потока
    tname = norm(teacher_name(stream))
    if not all(tok in tname for tok in norm(TARGET_TEACHER).split()):
        return False
    # расписание: все целевые слоты (день+время+ауд) должны присутствовать
    slots = schedule_slots(stream)
    want_times = [t.strip() for t in TARGET_TIMES.split(",") if t.strip()]
    want_day = norm(TARGET_DAY)
    want_room = norm(TARGET_ROOM)
    want_bld = norm(TARGET_BUILDING)
    for wt in want_times:
        ok = any(
            norm(day) == want_day
            and t == wt
            and norm(room) == want_room
            and (not want_bld or want_bld in norm(bld))
            for (day, t, room, bld) in slots
        )
        if not ok:
            return False
    return True


def find_target(auth, params):
    url = (
        f"{BASE_URL}/api/individual-curriculums/{params['curriculum_id']}"
        f"/curriculum/academic-streams?"
        + urllib.parse.urlencode({
            "subjectId": params["subject_id"],
            "studyYearsId": params["study_years_id"],
            "period": params["period"],
        })
    )
    data = auth.call("GET", url)
    streams = data if isinstance(data, list) else (data.get("content") or [])
    matches = [s for s in streams if matches_target(s)]
    if len(matches) == 1:
        return matches[0], streams
    if len(matches) > 1:
        log.error("Найдено %d потоков под фильтр — уточни TARGET_*!", len(matches))
        for m in matches:
            log.error("  id=%s teacher=%s", m.get("id"), teacher_name(m))
    else:
        log.warning("Целевой поток по фильтру не найден среди %d.", len(streams))
    return None, streams


# ============================================================
# ACTIONS (unselect / register)
# ============================================================

def unselect(auth, individual_curriculum_subject_id):
    url = f"{BASE_URL}/api/individual-curriculums/unselect-stream?" + urllib.parse.urlencode(
        {"individualCurriculumSubjectId": individual_curriculum_subject_id}
    )
    auth.call("PUT", url)


def register(auth, curriculum_id, academic_stream_id):
    url = (
        f"{BASE_URL}/api/individual-curriculums/{curriculum_id}/register?"
        + urllib.parse.urlencode({
            "academicStreamId": academic_stream_id,
            "systemCalendarEventTypeId": SYSTEM_CALENDAR_EVENT_TYPE_ID,
        })
    )
    auth.call("PUT", url)


def grab(auth, params, target):
    """Снимаемся с текущего потока и регистрируемся на целевой."""
    icsid = params["individual_curriculum_subject_id"]
    old_stream = params.get("current_stream_id")
    target_id = target["id"]

    log.warning("СНИМАЮСЬ с текущего потока (%s)", params.get("current_stream_code"))
    unselect(auth, icsid)

    log.warning("РЕГИСТРИРУЮСЬ на %s (%s)", TARGET_CODE, target_id)
    try:
        register(auth, params["curriculum_id"], target_id)
    except ApiError as e:
        log.error("Register не удался: %s", e)
        # Safety: пробуем вернуться в старый поток, чтобы не остаться без записи
        if old_stream:
            log.warning("Пробую вернуться в старый поток %s", old_stream)
            try:
                register(auth, params["curriculum_id"], old_stream)
                notify(
                    f"⚠️ Место было, но регистрация на {TARGET_CODE} не прошла "
                    f"({e.status}). Вернулся в старый поток "
                    f"{params.get('current_stream_code')}."
                )
            except ApiError as e2:
                log.error("Возврат тоже не удался: %s", e2)
                notify(
                    f"❗️СРОЧНО: не смог зарегистрироваться на {TARGET_CODE} "
                    f"И не смог вернуться в старый поток. Проверь вручную! ({e2.status})"
                )
        else:
            notify(f"⚠️ Регистрация на {TARGET_CODE} не прошла ({e.status}).")
        return False
    return True


# ============================================================
# MAIN LOOP
# ============================================================

def main():
    if not USERNAME or not PASSWORD:
        raise SystemExit("Заполни NARXOZ_USERNAME и NARXOZ_PASSWORD (в .env или окружении).")

    log.info("=" * 70)
    log.info("NARXOZ AUTO STREAM BOT (browser-free)")
    log.info("ЦЕЛЬ: %s | %s | %s | %s %s ауд.%s",
             TARGET_SUBJECT, TARGET_CODE, TARGET_TEACHER,
             TARGET_DAY, TARGET_TIMES, TARGET_ROOM)
    log.info("Интервал проверки: %ss", CHECK_INTERVAL)
    log.info("=" * 70)

    STATE["start_time"] = time.time()
    _tg_resolve_chat_id()
    tg_drain()

    auth = Auth(USERNAME, PASSWORD)
    auth.login()
    params = discover(auth)
    STATE["current_stream_code"] = params.get("current_stream_code")

    notify(
        f"🤖 Бот запущен.\nЦель: {TARGET_CODE} ({TARGET_TEACHER})\n"
        f"{TARGET_DAY} {TARGET_TIMES}, ауд.{TARGET_ROOM}\n"
        f"Текущий поток: {params.get('current_stream_code')}\n"
        f"Команды: /status /stats /help"
    )

    while True:
        STATE["checks"] += 1
        check = STATE["checks"]
        try:
            target, _ = find_target(auth, params)
            STATE["consec_errors"] = 0  # успешный запрос
            if target is None:
                wait(CHECK_INTERVAL)
                continue

            students, capacity, free = stream_seats(target)
            STATE["last_seats"] = (students, capacity, free)
            STATE["best_free"] = max(STATE["best_free"], free)
            STATE["last_check_time"] = time.time()

            # уже записаны в целевой?
            if target["id"] == params.get("current_stream_id"):
                log.info("Уже записан в целевой поток. Готово.")
                notify(f"✅ Уже записан в целевой поток {TARGET_CODE}.")
                return

            log.info("CHECK #%d | %s | %d/%d | FREE=%d",
                     check, TARGET_CODE, students, capacity, free)

            if free <= 0:
                wait(CHECK_INTERVAL)
                continue

            # МЕСТО ЕСТЬ
            log.warning("!!! ЕСТЬ МЕСТО: %s FREE=%d (%d/%d) !!!",
                        TARGET_CODE, free, students, capacity)
            notify(
                f"🎯 НАШЁЛ МЕСТО!\n{TARGET_CODE} ({TARGET_TEACHER})\n"
                f"Свободно: {free} ({students}/{capacity})\nРегистрирую..."
            )

            ok = grab(auth, params, target)
            if ok:
                # verify
                vt, _ = find_target(auth, params)
                verified = vt is not None and vt["id"] == target["id"] and any(
                    (st.get("username") or "").split("@")[0].lower()
                    == norm(USERNAME).split("@")[0]
                    for st in (vt.get("students") or [])
                )
                s2, c2, _ = stream_seats(vt) if vt else (0, 0, 0)
                notify(
                    f"✅ ГОТОВО! Зарегистрирован на {TARGET_CODE} "
                    f"({TARGET_TEACHER}).\n{TARGET_DAY} {TARGET_TIMES}, ауд.{TARGET_ROOM}\n"
                    f"Мест: {s2}/{c2}"
                    + ("" if verified else "\n(проверка списка не подтвердила — глянь вручную)")
                )
                log.info("SUCCESS. Регистрация завершена.")
                return

            # grab не удался — продолжаем ждать
            wait(CHECK_INTERVAL)

        except KeyboardInterrupt:
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError, ApiError) as e:
            # Ожидаемые временные сбои (таймаут/сеть/5xx) — без трейсбека, с бэкоффом.
            STATE["errors_total"] += 1
            STATE["consec_errors"] += 1
            STATE["last_error"] = f"{type(e).__name__}: {str(e)[:120]}"
            backoff = min(CHECK_INTERVAL * STATE["consec_errors"], 60)
            log.warning("CHECK #%d сеть/сервер недоступен (%d подряд): %s — повтор через %ds",
                        check, STATE["consec_errors"], STATE["last_error"], int(backoff))
            if STATE["consec_errors"] == 5:
                notify(f"⚠️ 5 ошибок подряд (сеть/сервер), продолжаю попытки.\n"
                       f"Посл.: {STATE['last_error']}")
            wait(backoff)
        except Exception as e:
            # Непредвиденное — полный трейсбек.
            STATE["errors_total"] += 1
            STATE["consec_errors"] += 1
            STATE["last_error"] = f"{type(e).__name__}: {str(e)[:120]}"
            log.exception("CHECK #%d непредвиденная ошибка: %s", check, e)
            wait(CHECK_INTERVAL)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log.info("Остановлено пользователем (Ctrl+C).")
    except Exception as e:
        log.exception("Критическая ошибка: %s", e)
        notify(f"❗️Бот упал: {e}")
