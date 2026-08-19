"""
NARXOZ AUTO STREAM BOT (browser-free) + Telegram Mini App

Полностью автоматический бот без браузера:
  - логин по логину/паролю через API, авто-обновление токена / relogin на 401;
  - МУЛЬТИ-ЦЕЛИ: следит за произвольным списком «целей» (предмет+поток).
    Каждая цель: авто-запись или только уведомление; вкл/выкл;
  - если у цели появляется место (или поток вообще открывается) —
    авто-регистрация (unselect текущего -> register нового, откат при неудаче)
    либо пуш-уведомление;
  - хардкодная дефолтная цель (env TARGET_*) заводится при первом старте,
    её можно выключить/удалить или добавить любые другие через мини-апп;
  - Telegram-команды /status /stats /app /targets /help;
  - Telegram Mini App (таблицы предметов и потоков как на сайте) —
    отдаётся встроенным HTTP-сервером, HTTPS терминирует Caddy.

Конфиг — из переменных окружения (или .env рядом со скриптом).
"""

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_dotenv(BASE_DIR / ".env")


def env(name, default=None):
    value = os.environ.get(name)
    return value if value not in (None, "") else default


BASE_URL = env("NARXOZ_BASE_URL", "https://du.narxoz.kz")

USERNAME = env("NARXOZ_USERNAME")
PASSWORD = env("NARXOZ_PASSWORD")

TELEGRAM_BOT_TOKEN = env("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = env("TELEGRAM_CHAT_ID", "@dake_ku")

# --- Дефолтная (хардкодная) цель ---
TARGET_SUBJECT = env("TARGET_SUBJECT", "Модели аутентификации и безопасности")
TARGET_CODE = env("TARGET_CODE", "CYB4002-ENG-8")
TARGET_TEACHER = env("TARGET_TEACHER", "Абдуллаев Алишер Анварулы")
TARGET_DAY = env("TARGET_DAY", "SATURDAY")
TARGET_TIMES = env("TARGET_TIMES", "11:00-12:15,12:30-13:45")
TARGET_ROOM = env("TARGET_ROOM", "503")
TARGET_BUILDING = env("TARGET_BUILDING", "Главный учебный корпус")

SYSTEM_CALENDAR_EVENT_TYPE_ID = env(
    "SYSTEM_CALENDAR_EVENT_TYPE_ID", "e9de64d5-9cc2-4d52-9c2f-5aaf3b54ab22"
)

CHECK_INTERVAL = float(env("CHECK_INTERVAL", "10"))
HTTP_TIMEOUT = float(env("HTTP_TIMEOUT", "20"))

# Mini App / HTTP server
WEBAPP_URL = env("WEBAPP_URL")               # напр. https://tg-sabak.duckdns.org
HTTP_PORT = int(env("HTTP_PORT", "8080"))

DATA_DIR = Path(env("DATA_DIR", str(BASE_DIR / "data")))
TARGETS_FILE = DATA_DIR / "targets.json"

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
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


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
# AUTH (login + auto refresh, thread-safe)
# ============================================================

class Auth:
    def __init__(self, username, password):
        self.username = username
        self.password = password
        self.token = None
        self.exp = 0
        self.lock = threading.Lock()

    def _decode_exp(self, token):
        try:
            payload = token.split(".")[1]
            payload += "=" * (-len(payload) % 4)
            return int(json.loads(base64.urlsafe_b64decode(payload)).get("exp", 0))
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
        # Логин под локом (double-check), чтения токена — без лока (конкурентно).
        if not self.token or (self.exp and time.time() > self.exp - 60):
            with self.lock:
                if not self.token or (self.exp and time.time() > self.exp - 60):
                    self.login()
        return self.token

    def call(self, method, url, json_body=None):
        """API-вызов с авто-перелогином. Чтения идут параллельно — лок только на логин."""
        token = self.valid_token()
        try:
            return api_json(method, url, token, json_body)
        except ApiError as e:
            if e.status == 401:
                log.warning("401 -> перелогин")
                with self.lock:
                    self.login()
                return api_json(method, url, self.token, json_body)
            raise


AUTH = None  # заполняется в main()

# --- лёгкий TTL-кэш (общий для монитора и HTTP-эндпоинтов), чтобы не долбить Narxoz ---
CACHE_TTL = float(env("CACHE_TTL", "30"))
_cache = {}
_cache_lock = threading.Lock()
_pool = ThreadPoolExecutor(max_workers=int(env("FETCH_WORKERS", "8")))


def cached(key, producer, ttl=CACHE_TTL):
    now = time.time()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and hit[0] > now:
            return hit[1]
    value = producer()  # сеть — вне лока
    with _cache_lock:
        _cache[key] = (now + ttl, value)
    return value


def cache_clear(prefix=""):
    with _cache_lock:
        for k in [k for k in _cache if k.startswith(prefix)]:
            _cache.pop(k, None)


# ============================================================
# RUNTIME STATE
# ============================================================

STATE = {
    "start_time": time.time(),
    "checks": 0,
    "errors_total": 0,
    "consec_errors": 0,
    "last_check_time": 0,
    "last_error": "",
    "tg_offset": 0,
    "target_status": {},   # target_id -> строка статуса
}
NOTIFIED = set()           # target_id, по которым уже слали «есть место» (notify-режим)

TARGETS_LOCK = threading.Lock()
ACTION_LOCK = threading.Lock()   # вокруг unselect+register (не даём двум записям пересечься)
OWNER_ID = None                  # числовой Telegram id владельца (для доступа к мини-аппу)


def fmt_dur(sec):
    sec = int(sec)
    h, m, s = sec // 3600, (sec % 3600) // 60, sec % 60
    if h:
        return f"{h}ч {m}м"
    if m:
        return f"{m}м {s}с"
    return f"{s}с"


# ============================================================
# TARGETS store (JSON, персистентно)
# ============================================================

def load_targets():
    try:
        return json.loads(TARGETS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return []


def save_targets(targets):
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        TARGETS_FILE.write_text(
            json.dumps(targets, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError as e:
        log.warning("save_targets: %s", e)


def upsert_target(target):
    with TARGETS_LOCK:
        targets = load_targets()
        for i, t in enumerate(targets):
            if t.get("id") == target.get("id"):
                targets[i] = target
                break
        else:
            targets.append(target)
        save_targets(targets)


def set_target_field(tid, **fields):
    with TARGETS_LOCK:
        targets = load_targets()
        for t in targets:
            if t.get("id") == tid:
                t.update(fields)
        save_targets(targets)


def delete_target(tid):
    with TARGETS_LOCK:
        targets = [t for t in load_targets() if t.get("id") != tid]
        save_targets(targets)


# ============================================================
# TELEGRAM
# ============================================================

_tg_chat_id = TELEGRAM_CHAT_ID


def _tg_resolve_chat_id():
    global _tg_chat_id
    if not TELEGRAM_BOT_TOKEN or not _tg_chat_id or not str(_tg_chat_id).startswith("@"):
        return
    want = str(_tg_chat_id).lstrip("@").lower()
    try:
        status, body = _request(
            "GET", f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates"
        )
        for upd in reversed(json.loads(body).get("result", [])):
            chat = (upd.get("message") or upd.get("edited_message") or {}).get("chat", {})
            if str(chat.get("username", "")).lower() == want:
                _tg_chat_id = str(chat["id"])
                log.info("Telegram chat_id для @%s -> %s", want, _tg_chat_id)
                return
        log.warning("Не нашёл chat_id для %s. Пусть @%s напишет боту /start.",
                    TELEGRAM_CHAT_ID, want)
    except Exception as e:
        log.warning("getUpdates ошибка: %s", e)


def notify(text):
    log.info("TG: %s", text.replace("\n", " | "))
    if not TELEGRAM_BOT_TOKEN or not _tg_chat_id:
        log.warning("Telegram не настроен — пропускаю отправку.")
        return
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        payload = {"chat_id": _tg_chat_id, "text": text, "disable_web_page_preview": True}
        status, body = _request("POST", url, json_body=payload)
        if not (200 <= status < 300):
            log.warning("Telegram send HTTP %s: %s", status, body[:200])
    except Exception as e:
        log.warning("Telegram send ошибка: %s", e)


def tg_api(method, **params):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    _, body = _request("GET", url)
    return json.loads(body)


def tg_drain():
    if not TELEGRAM_BOT_TOKEN:
        return
    try:
        res = tg_api("getUpdates", offset=-1, timeout=0).get("result", [])
        if res:
            STATE["tg_offset"] = res[-1]["update_id"] + 1
    except Exception as e:
        log.warning("tg_drain: %s", e)


def send_app_button():
    if not TELEGRAM_BOT_TOKEN or not _tg_chat_id:
        return
    if not WEBAPP_URL:
        notify("Мини-апп ещё не настроен (нет WEBAPP_URL). Пользуйся /targets /status.")
        return
    payload = {
        "chat_id": _tg_chat_id,
        "text": "🖥 Панель управления — предметы, потоки, цели:",
        "reply_markup": {
            "inline_keyboard": [[{"text": "Открыть мини-апп",
                                  "web_app": {"url": WEBAPP_URL}}]]
        },
    }
    try:
        _request("POST", f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
                 json_body=payload)
    except Exception as e:
        log.warning("send_app_button: %s", e)


def status_text():
    up = time.time() - STATE["start_time"]
    lines = ["📊 СТАТУС", f"Аптайм: {fmt_dur(up)} | проверок: {STATE['checks']}",
             f"Ошибок: {STATE['errors_total']} (подряд {STATE['consec_errors']})"]
    if STATE["last_check_time"]:
        lines.append(f"Посл. проверка: {int(time.time() - STATE['last_check_time'])}с назад")
    lines.append("")
    lines.append("🎯 ЦЕЛИ:")
    for t in load_targets():
        mark = "🟢" if t.get("enabled") else "⚪️"
        mode = "авто" if t.get("auto_register") else "уведомл."
        st = STATE["target_status"].get(t.get("id"), "—")
        lines.append(f"{mark} {t.get('stream_code') or t.get('name')} [{mode}] — {st}")
    if STATE["last_error"]:
        lines.append(f"\nПосл. ошибка: {STATE['last_error']}")
    return "\n".join(lines)


def stats_text():
    up = time.time() - STATE["start_time"]
    rate = STATE["checks"] / (up / 60) if up > 0 else 0
    return "\n".join([
        "📈 АНАЛИТИКА",
        f"Всего проверок: {STATE['checks']}",
        f"Темп: {rate:.1f}/мин",
        f"Активных целей: {sum(1 for t in load_targets() if t.get('enabled'))}",
        f"Всего целей: {len(load_targets())}",
        f"Ошибок: {STATE['errors_total']} (подряд {STATE['consec_errors']})",
        f"Аптайм: {fmt_dur(up)}",
    ])


def targets_text():
    targets = load_targets()
    if not targets:
        return "Целей нет. Открой мини-апп (/app) и добавь."
    lines = ["🎯 ЦЕЛИ:"]
    for t in targets:
        mark = "🟢вкл" if t.get("enabled") else "⚪️выкл"
        mode = "авто-запись" if t.get("auto_register") else "уведомление"
        st = STATE["target_status"].get(t.get("id"), "—")
        lines.append(f"• {t.get('name')}")
        lines.append(f"  поток {t.get('stream_code') or t.get('stream_id')} | {mark} | {mode} | {st}")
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
        elif cmd == "targets":
            notify(targets_text())
        elif cmd == "app":
            send_app_button()
        elif cmd == "help":
            notify("Команды:\n/app — мини-апп (предметы, потоки, цели)\n"
                   "/status — статус + цели\n/targets — список целей\n"
                   "/stats — аналитика\n/help — помощь")
        else:
            notify(f"Неизвестная команда: /{cmd}\n/help — список")


def wait(seconds):
    end = time.time() + seconds
    while True:
        poll_commands()
        remain = end - time.time()
        if remain <= 0:
            return
        time.sleep(min(2.0, remain))


# ============================================================
# NARXOZ API helpers
# ============================================================

def norm(s):
    if s is None:
        return ""
    return re.sub(r"\s+", " ", str(s).replace(" ", " ")).strip().lower()


def teacher_name(stream):
    for staff in stream.get("academicStreamStaffs") or []:
        ui = (staff.get("user") or {}).get("userInfo") or {}
        parts = [ui.get("lastName"), ui.get("firstName"), ui.get("middleName")]
        name = " ".join(p for p in parts if p)
        if name:
            return name
    return ""


def schedule_slots(stream):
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


def streams_url(t):
    return (
        f"{BASE_URL}/api/individual-curriculums/{t['curriculum_id']}"
        f"/curriculum/academic-streams?"
        + urllib.parse.urlencode({
            "subjectId": t["subject_id"],
            "studyYearsId": t["study_years_id"],
            "period": t.get("period") or 1,
        })
    )


def _fetch_streams_raw(t):
    data = AUTH.call("GET", streams_url(t))
    return data if isinstance(data, list) else (data.get("content") or [])


def fetch_streams(t, fresh=False):
    """Потоки предмета. fresh=True (монитор) — всегда свежие; иначе из TTL-кэша."""
    if fresh:
        streams = _fetch_streams_raw(t)
        with _cache_lock:
            _cache["streams:" + str(t["subject_id"])] = (time.time() + CACHE_TTL, streams)
        return streams
    return cached("streams:" + str(t["subject_id"]), lambda: _fetch_streams_raw(t))


def fetch_all_streams(subjects):
    """Параллельно тянет потоки по всем предметам (кэш + пул потоков)."""
    return list(_pool.map(lambda s: (s, fetch_streams(s)), subjects))


def matches_fuzzy(stream, t):
    """Матч по код+препод+расписание (для дефолтной цели: код не уникален)."""
    if norm(stream.get("code")) != norm(t.get("stream_code")):
        return False
    tname = norm(teacher_name(stream))
    if not all(tok in tname for tok in norm(t.get("teacher", "")).split()):
        return False
    slots = schedule_slots(stream)
    want_times = [x.strip() for x in (t.get("times") or "").split(",") if x.strip()]
    want_day, want_room = norm(t.get("day")), norm(t.get("room"))
    want_bld = norm(t.get("building"))
    for wt in want_times:
        ok = any(
            norm(day) == want_day and tt == wt and norm(room) == want_room
            and (not want_bld or want_bld in norm(bld))
            for (day, tt, room, bld) in slots
        )
        if not ok:
            return False
    return True


def pick_stream(streams, t):
    """Возвращает нужный поток или None (ещё не открыт / не найден)."""
    if t.get("stream_id"):
        for s in streams:
            if s.get("id") == t["stream_id"]:
                return s
        return None
    if t.get("match") == "fuzzy":
        ms = [s for s in streams if matches_fuzzy(s, t)]
        if len(ms) > 1:
            log.error("Цель '%s': под fuzzy подходит %d потоков — уточни.", t.get("name"), len(ms))
            return None
        return ms[0] if ms else None
    code = norm(t.get("stream_code"))
    ms = [s for s in streams if norm(s.get("code")) == code]
    if len(ms) > 1:
        log.warning("Цель '%s': код %s не уникален (%d) — беру первый.",
                    t.get("name"), t.get("stream_code"), len(ms))
    return ms[0] if ms else None


def unselect(icsid):
    AUTH.call("PUT", f"{BASE_URL}/api/individual-curriculums/unselect-stream?"
              + urllib.parse.urlencode({"individualCurriculumSubjectId": icsid}))


def register(curriculum_id, academic_stream_id):
    AUTH.call("PUT", f"{BASE_URL}/api/individual-curriculums/{curriculum_id}/register?"
              + urllib.parse.urlencode({
                  "academicStreamId": academic_stream_id,
                  "systemCalendarEventTypeId": SYSTEM_CALENDAR_EVENT_TYPE_ID,
              }))


def grab_stream(icsid, curriculum_id, new_id, old_id, label):
    """unselect текущего -> register нового; при неудаче откат в старый.
    Возвращает (ok, message)."""
    with ACTION_LOCK:
        log.warning("СНИМАЮСЬ (icsid=%s) -> РЕГИСТРИРУЮ %s (%s)", icsid, label, new_id)
        unselect(icsid)
        try:
            register(curriculum_id, new_id)
            cache_clear()  # регистрация изменила данные — сбрасываем кэш
            return True, f"Зарегистрирован на {label}."
        except ApiError as e:
            log.error("Register не удался: %s", e)
            if old_id:
                try:
                    register(curriculum_id, old_id)
                    return False, (f"Место было, но регистрация на {label} не прошла "
                                   f"({e.status}). Вернулся в старый поток.")
                except ApiError as e2:
                    return False, (f"❗️СРОЧНО: не записался на {label} И не вернулся в "
                                   f"старый поток ({e2.status}). Проверь вручную!")
            return False, f"Регистрация на {label} не прошла ({e.status})."


# ============================================================
# DISCOVERY (для сидирования дефолтной цели)
# ============================================================

def _all_subjects_raw():
    curriculums = AUTH.call("GET", f"{BASE_URL}/api/individual-curriculums")

    def subjects_of(cur):
        cid = cur["id"]
        rows = AUTH.call("GET", f"{BASE_URL}/api/individual-curriculums/{cid}/subjects")
        out = []
        for row in rows:
            subj = row.get("subject") or {}
            name = subj.get("nameRu") or subj.get("nameEn") or subj.get("nameKz") or ""
            out.append({
                "curriculum_id": cid,
                "icsid": row["id"],
                "subject_id": row["subjectId"],
                "study_years_id": row["studyYearsId"],
                "period": row.get("studyPeriod") or 1,
                "name": name,
                "current_stream_id": row.get("academicStreamId"),
                "current_stream_code": (row.get("academicStream") or {}).get("code"),
            })
        return out

    result = []
    for part in _pool.map(subjects_of, curriculums):  # планы — параллельно
        result.extend(part)
    return result


def all_subjects():
    """Плоский список всех предметов (TTL-кэш)."""
    return cached("subjects", _all_subjects_raw)


def seed_default_target():
    """Заводит хардкодную цель при первом старте (если её ещё нет)."""
    if any(t.get("id") == "default" for t in load_targets()):
        return
    want = norm(TARGET_SUBJECT)
    subj = next((s for s in all_subjects() if want and want in norm(s["name"])), None)
    if not subj:
        log.warning("Дефолтная цель: предмет '%s' не найден — пропускаю сид.", TARGET_SUBJECT)
        return
    target = {
        "id": "default",
        "name": subj["name"],
        "curriculum_id": subj["curriculum_id"],
        "icsid": subj["icsid"],
        "subject_id": subj["subject_id"],
        "study_years_id": subj["study_years_id"],
        "period": subj["period"],
        "current_stream_id": subj["current_stream_id"],
        "stream_id": None,           # определим при первом матче (код не уникален)
        "stream_code": TARGET_CODE,
        "teacher": TARGET_TEACHER,
        "day": TARGET_DAY,
        "times": TARGET_TIMES,
        "room": TARGET_ROOM,
        "building": TARGET_BUILDING,
        "match": "fuzzy",
        "auto_register": True,
        "enabled": True,
    }
    upsert_target(target)
    log.info("Дефолтная цель заведена: %s (%s)", subj["name"], TARGET_CODE)


# ============================================================
# MONITOR: обработка одной цели
# ============================================================

def process_target(t):
    tid = t.get("id")
    streams = fetch_streams(t, fresh=True)  # монитору нужны живые места
    s = pick_stream(streams, t)
    if s is None:
        STATE["target_status"][tid] = "поток не открыт"
        NOTIFIED.discard(tid)
        return
    students, capacity, free = stream_seats(s)
    STATE["target_status"][tid] = f"{students}/{capacity} своб.{free}"

    if s["id"] == t.get("current_stream_id"):
        STATE["target_status"][tid] = f"записан ✓ ({students}/{capacity})"
        if t.get("enabled"):
            set_target_field(tid, enabled=False)
            notify(f"✅ Уже записан на {t.get('stream_code') or t.get('name')} — цель выключена.")
        return

    if free <= 0:
        NOTIFIED.discard(tid)
        return

    label = t.get("stream_code") or s.get("code") or t.get("name")
    if t.get("auto_register"):
        notify(f"🎯 Есть место: {label} (своб.{free}). Регистрирую...")
        ok, message = grab_stream(t["icsid"], t["curriculum_id"], s["id"],
                                  t.get("current_stream_id"), label)
        notify(("✅ " if ok else "⚠️ ") + message)
        if ok:
            set_target_field(tid, enabled=False, current_stream_id=s["id"])
            STATE["target_status"][tid] = "записан ✓"
    else:
        if tid not in NOTIFIED:
            NOTIFIED.add(tid)
            notify(f"🔔 Появилось место: {label} ({students}/{capacity}, своб.{free}).\n"
                   f"Открой мини-апп чтобы записаться: /app")


# ============================================================
# HTTP SERVER + MINI APP API
# ============================================================

def verify_init_data(init_data):
    """Проверяет подпись Telegram WebApp initData. Возвращает user dict или None."""
    if not init_data or not TELEGRAM_BOT_TOKEN:
        return None
    try:
        pairs = {k: v[0] for k, v in
                 urllib.parse.parse_qs(init_data, keep_blank_values=True).items()}
        their_hash = pairs.pop("hash", None)
        if not their_hash:
            return None
        dcs = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs))
        secret = hmac.new(b"WebAppData", TELEGRAM_BOT_TOKEN.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, their_hash):
            return None
        if time.time() - int(pairs.get("auth_date", "0")) > 86400:
            return None
        return json.loads(pairs.get("user", "{}"))
    except Exception:
        return None


def api_streams(q):
    t = {
        "curriculum_id": q["curriculum_id"][0],
        "subject_id": q["subject_id"][0],
        "study_years_id": q["study_years_id"][0],
        "period": q.get("period", ["1"])[0],
    }
    out = []
    for s in fetch_streams(t):
        students, capacity, free = stream_seats(s)
        out.append({
            "id": s.get("id"),
            "code": s.get("code"),
            "teacher": teacher_name(s),
            "slots": [f"{day} {tt} · {room}" for (day, tt, room, _b) in schedule_slots(s)],
            "students": students,
            "capacity": capacity,
            "free": free,
        })
    return out


def api_my():
    """Мои текущие регистрации + слоты расписания (параллельно, из кэша)."""
    subjects = all_subjects()
    registered = [s for s in subjects if s.get("current_stream_id")]
    streams_by_subj = {s["subject_id"]: st for s, st in fetch_all_streams(registered)}
    out = []
    for s in subjects:
        item = {"name": s["name"], "code": s.get("current_stream_code"),
                "stream_id": s.get("current_stream_id"), "teacher": "",
                "slots": [], "registered": bool(s.get("current_stream_id"))}
        if s.get("current_stream_id"):
            cur = next((x for x in streams_by_subj.get(s["subject_id"], [])
                        if x.get("id") == s["current_stream_id"]), None)
            if cur:
                item["teacher"] = teacher_name(cur)
                item["slots"] = [{"day": day, "time": tt, "room": room}
                                 for (day, tt, room, _b) in schedule_slots(cur)]
        out.append(item)
    return out


def _slot_minutes(slots):
    out = []
    for (day, tt, _room, _bld) in slots:
        try:
            a, b = tt.split("-")
            out.append((day.upper(), int(a[:2]) * 60 + int(a[3:5]),
                        int(b[:2]) * 60 + int(b[3:5])))
        except Exception:
            pass
    return out


def _conflict(a, b):
    for (d1, s1, e1) in a:
        for (d2, s2, e2) in b:
            if d1 == d2 and s1 < e2 and s2 < e1:
                return True
    return False


WEEKDAYS = {"MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY"}


def _cand_pref(c, profile):
    """Меньше = предпочтительнее. Чтобы первое найденное решение было хорошим."""
    days = set(d for (d, _s, _e) in c["m"])
    if profile == "work":
        if days and days <= {"SATURDAY"}:
            return 0
        morning = all(e <= 13 * 60 for (d, _s, e) in c["m"] if d in WEEKDAYS)
        return 1 if morning else 2
    return len(days)  # study: кандидат на меньшем числе дней — лучше


def api_plan(profile):
    """Эвристический подбор расписания: по одному потоку на предмет, без
    пересечений, под профиль. profile: 'work' (максимум суббота, будни —
    единым утренним/вечерним блоком) или 'study' (плотно, минимум дней).
    Возвращает предложение — регистрация остаётся ручной (необратимо)."""
    cand_lists = []
    for s, streams in fetch_all_streams(all_subjects()):
        cands = []
        for x in streams:
            _st, _cap, free = stream_seats(x)
            is_cur = x.get("id") == s.get("current_stream_id")
            if free > 0 or is_cur:
                cands.append({
                    "subject": s["name"], "code": x.get("code"),
                    "stream_id": x.get("id"), "current": is_cur, "free": free,
                    "m": _slot_minutes(schedule_slots(x)),
                })
        if cands:
            # порядок под профиль -> первое найденное решение уже хорошее (важно при отсечке)
            cands.sort(key=lambda c: _cand_pref(c, profile))
            cand_lists.append(cands)

    order = sorted(cand_lists, key=len)
    best = {"score": None}
    nodes = [0]
    CAP = 20000            # ponytail: предел перебора; кандидаты упорядочены — отсечка не вредит
    deadline = time.time() + 2.0   # и жёсткий бюджет по времени, чтобы не грузить CPU

    def score(chosen):
        placed = [c for c in chosen if c]
        unplaced = len(chosen) - len(placed)
        days = {}
        for c in placed:
            for (d, s, e) in c["m"]:
                days.setdefault(d, []).append((s, e))
        sc = -1000 * unplaced
        used = set(days)
        if profile == "work":
            wd = used & WEEKDAYS
            sc -= 100 * len(wd)
            morning = all(e <= 13 * 60 for d in wd for (s, e) in days[d])
            evening = all(s >= 16 * 60 for d in wd for (s, e) in days[d])
            if wd and not (morning or evening):
                sc -= 50
        else:
            sc -= 100 * len(used)
        return sc, unplaced, sorted(used)

    stopped = [False]

    def bt(i, chosen, occupied):
        nodes[0] += 1
        if nodes[0] > CAP or time.time() > deadline:
            stopped[0] = True
            return
        if i == len(order):
            m = score(chosen)
            if best["score"] is None or m[0] > best["score"]:
                best.update(score=m[0], chosen=list(chosen), meta=m)
            return
        for cand in order[i]:
            if not _conflict(cand["m"], occupied):
                bt(i + 1, chosen + [cand], occupied + cand["m"])
        bt(i + 1, chosen + [None], occupied)  # пропустить предмет

    bt(0, [], [])

    def fmt(m):
        return sorted(f"{d} {s // 60:02d}:{s % 60:02d}-{e // 60:02d}:{e % 60:02d}"
                      for (d, s, e) in m)

    assignment = []
    for cand in best.get("chosen", []):
        if cand:
            assignment.append({"subject": cand["subject"], "code": cand["code"],
                               "stream_id": cand["stream_id"], "current": cand["current"],
                               "free": cand["free"], "slots": fmt(cand["m"])})
        else:
            assignment.append({"unplaced": True})
    _sc, unplaced, days = best.get("meta", (0, 0, []))
    return {"profile": profile, "assignment": assignment, "days": days,
            "unplaced": unplaced, "capped": stopped[0]}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, obj=None, raw=None, ctype="application/json; charset=utf-8"):
        body = raw if raw is not None else json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _auth(self):
        user = verify_init_data(self.headers.get("X-Init-Data", ""))
        if not user:
            return None
        if OWNER_ID and str(user.get("id")) != str(OWNER_ID):
            return None
        return user

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(length) or b"{}") if length else {}

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        if u.path in ("/", "/index.html"):
            try:
                html = (BASE_DIR / "miniapp.html").read_bytes()
            except OSError:
                html = b"<h1>miniapp.html not found</h1>"
            return self._send(200, raw=html, ctype="text/html; charset=utf-8")
        if u.path == "/health":
            return self._send(200, {"ok": True})
        if u.path.startswith("/api/"):
            if not self._auth():
                return self._send(401, {"error": "unauthorized"})
            q = urllib.parse.parse_qs(u.query)
            try:
                if u.path == "/api/subjects":
                    return self._send(200, {"subjects": all_subjects()})
                if u.path == "/api/streams":
                    return self._send(200, {"streams": api_streams(q)})
                if u.path == "/api/my":
                    return self._send(200, {"items": api_my()})
                if u.path == "/api/plan":
                    return self._send(200, api_plan(q.get("profile", ["study"])[0]))
                if u.path == "/api/targets":
                    return self._send(200, {"targets": load_targets(),
                                            "status": STATE["target_status"]})
            except Exception as e:
                log.warning("API GET %s: %s", u.path, e)
                return self._send(500, {"error": str(e)})
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        if not self._auth():
            return self._send(401, {"error": "unauthorized"})
        try:
            body = self._body()
            if u.path == "/api/register":
                ok, message = grab_stream(
                    body["icsid"], body["curriculum_id"], body["stream_id"],
                    body.get("old_stream_id"), body.get("label") or body["stream_id"],
                )
                notify(("✅ " if ok else "⚠️ ") + message)
                return self._send(200, {"ok": ok, "message": message})
            if u.path == "/api/targets":
                tid = uuid.uuid4().hex[:8]
                target = {
                    "id": tid, "match": "id", "enabled": True,
                    "auto_register": bool(body.get("auto_register", True)),
                }
                for k in ("name", "curriculum_id", "icsid", "subject_id",
                          "study_years_id", "period", "current_stream_id",
                          "stream_id", "stream_code"):
                    target[k] = body.get(k)
                upsert_target(target)
                return self._send(200, {"ok": True, "id": tid})
            if u.path == "/api/targets/toggle":
                set_target_field(body["id"], enabled=bool(body.get("enabled")))
                return self._send(200, {"ok": True})
            if u.path == "/api/targets/mode":
                set_target_field(body["id"], auto_register=bool(body.get("auto_register")))
                return self._send(200, {"ok": True})
            if u.path == "/api/targets/delete":
                delete_target(body["id"])
                NOTIFIED.discard(body["id"])
                STATE["target_status"].pop(body["id"], None)
                return self._send(200, {"ok": True})
        except Exception as e:
            log.warning("API POST %s: %s", u.path, e)
            return self._send(500, {"error": str(e)})
        return self._send(404, {"error": "not found"})


def start_http_server():
    srv = ThreadingHTTPServer(("0.0.0.0", HTTP_PORT), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log.info("HTTP-сервер мини-аппа слушает :%d", HTTP_PORT)


# ============================================================
# MAIN LOOP
# ============================================================

def main():
    global AUTH, OWNER_ID
    if not USERNAME or not PASSWORD:
        raise SystemExit("Заполни NARXOZ_USERNAME и NARXOZ_PASSWORD (в .env).")

    STATE["start_time"] = time.time()
    log.info("=" * 70)
    log.info("NARXOZ AUTO STREAM BOT + Mini App")
    log.info("WEBAPP_URL=%s | HTTP_PORT=%d | интервал=%ss",
             WEBAPP_URL or "(не задан)", HTTP_PORT, CHECK_INTERVAL)
    log.info("=" * 70)

    _tg_resolve_chat_id()
    tg_drain()
    if _tg_chat_id and str(_tg_chat_id).lstrip("-").isdigit():
        OWNER_ID = str(_tg_chat_id)

    AUTH = Auth(USERNAME, PASSWORD)
    AUTH.login()
    seed_default_target()
    start_http_server()

    notify("🤖 Бот запущен.\nКоманды: /app /status /targets /stats /help"
           + ("" if WEBAPP_URL else "\n(мини-апп без WEBAPP_URL недоступен)"))

    while True:
        STATE["checks"] += 1
        check = STATE["checks"]
        try:
            targets = [t for t in load_targets() if t.get("enabled")]
            for t in targets:
                process_target(t)
            STATE["consec_errors"] = 0
            STATE["last_check_time"] = time.time()
            if targets:
                log.info("CHECK #%d | целей: %d | %s", check, len(targets),
                         " ; ".join(f"{t.get('stream_code') or t.get('name')}="
                                    f"{STATE['target_status'].get(t.get('id'), '?')}"
                                    for t in targets))
            wait(CHECK_INTERVAL)
        except KeyboardInterrupt:
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError, ApiError) as e:
            STATE["errors_total"] += 1
            STATE["consec_errors"] += 1
            STATE["last_error"] = f"{type(e).__name__}: {str(e)[:120]}"
            backoff = min(CHECK_INTERVAL * STATE["consec_errors"], 60)
            log.warning("CHECK #%d сеть/сервер недоступен (%d подряд): %s — повтор через %ds",
                        check, STATE["consec_errors"], STATE["last_error"], int(backoff))
            if STATE["consec_errors"] == 5:
                notify(f"⚠️ 5 ошибок подряд (сеть/сервер), продолжаю.\nПосл.: {STATE['last_error']}")
            wait(backoff)
        except Exception as e:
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
