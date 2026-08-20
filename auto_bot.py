"""
NARXOZ AUTO STREAM BOT (browser-free) + Telegram Mini App — МУЛЬТИЮЗЕР

- Каждый пользователь входит своим логином/паролём Narxoz (хранятся в SQLite
  зашифрованными, Fernet). Бот работает от его имени: расписание, места,
  цели-слежка, авто-запись.
- Доступ по одобрению: заявка -> уведомление админу с кнопками -> админ
  одобряет/блокирует. Пока не одобрен — запросы к данным не проходят.
- Админ (владелец): лимит юзеров, рассылка всем, список/одобрение юзеров.
- SQLite + миграции (PRAGMA user_version). Бэкенд устойчив: ошибки одного
  юзера не роняют цикл; все хендлеры обёрнуты.
- Оптимизация: конкурентные чтения (лок только на логин), TTL-кэш на юзера,
  параллельные запросы (пул потоков), ограниченный планировщик.

Конфиг — из переменных окружения (или .env рядом со скриптом).
"""

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:
    from cryptography.fernet import Fernet
except Exception:  # библиотека может отсутствовать локально — деградируем аккуратно
    Fernet = None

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

USERNAME = env("NARXOZ_USERNAME")           # учётка владельца (админа)
PASSWORD = env("NARXOZ_PASSWORD")

TELEGRAM_BOT_TOKEN = env("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = env("TELEGRAM_CHAT_ID", "@dake_ku")
ADMIN_ID = env("ADMIN_ID")                   # можно задать явно; иначе — из chat_id

# --- Дефолтная (хардкодная) цель владельца ---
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

CHECK_INTERVAL = float(env("CHECK_INTERVAL", "20"))   # щадящий к Narxoz
HTTP_TIMEOUT = float(env("HTTP_TIMEOUT", "20"))
USER_PAUSE = float(env("USER_PAUSE", "0.5"))          # пауза между юзерами в цикле
NEWSTREAM_SCAN = float(env("NEWSTREAM_SCAN", "180"))  # как часто сканить новые потоки, сек
MAX_USERS_DEFAULT = env("MAX_USERS", "20")

WEBAPP_URL = env("WEBAPP_URL")
HTTP_PORT = int(env("HTTP_PORT", "8080"))

DATA_DIR = Path(env("DATA_DIR", str(BASE_DIR / "data")))
TARGETS_FILE = DATA_DIR / "targets.json"     # legacy — импортируется в БД
DB_PATH = DATA_DIR / "bot.db"

LOG_DIR = BASE_DIR / "logs"
for _d in (DATA_DIR, LOG_DIR):
    try:
        _d.mkdir(parents=True, exist_ok=True)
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
    log.warning("Файловый лог недоступен — только stdout.")


# ============================================================
# CRYPTO (Fernet) — шифрование паролей Narxoz в БД
# ============================================================

def _resolve_fernet_key():
    """Ключ шифрования: приоритет — сохранённый в томе (стабилен между деплоями);
    иначе env FERNET_KEY или свежесгенерированный, и сохраняем его в том."""
    kf = DATA_DIR / "fernet.key"
    try:
        if kf.exists():
            return kf.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    key = env("FERNET_KEY") or base64.urlsafe_b64encode(os.urandom(32)).decode()
    try:
        kf.write_text(key, encoding="utf-8")
    except OSError as e:
        log.warning("Не смог сохранить fernet.key в том (%s) — ключ не переживёт рестарт.", e)
    return key


_fernet = None
if Fernet:
    try:
        _fernet = Fernet(_resolve_fernet_key().encode())
        log.info("Шифрование паролей: включено.")
    except Exception as e:
        log.error("Fernet init не удался (%s) — пароли будут в открытом виде!", e)
if not _fernet:
    log.warning("Шифрование выключено (нет cryptography) — деградация в plain.")


def enc(s):
    if not s:
        return s
    return _fernet.encrypt(s.encode()).decode() if _fernet else "plain:" + s


def dec(s):
    if not s:
        return s
    if s.startswith("plain:"):
        return s[6:]
    if _fernet:
        try:
            return _fernet.decrypt(s.encode()).decode()
        except Exception:
            return ""
    return s


# ============================================================
# DB (SQLite + миграции)
# ============================================================

_db_lock = threading.Lock()

MIGRATIONS = [
    # v1 — начальная схема
    """
    CREATE TABLE IF NOT EXISTS users(
        tg_id INTEGER PRIMARY KEY,
        username TEXT, name TEXT,
        narxoz_username TEXT, narxoz_password_enc TEXT,
        status TEXT NOT NULL DEFAULT 'pending',
        created_at INTEGER, approved_at INTEGER
    );
    CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE IF NOT EXISTS targets(
        id TEXT PRIMARY KEY, tg_id INTEGER NOT NULL, data TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_targets_tg ON targets(tg_id);
    """,
]


def _db():
    conn = sqlite3.connect(str(DB_PATH), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def migrate():
    with _db_lock:
        conn = _db()
        try:
            v = conn.execute("PRAGMA user_version").fetchone()[0]
            for i in range(v, len(MIGRATIONS)):
                conn.executescript(MIGRATIONS[i])
                conn.execute(f"PRAGMA user_version={i + 1}")
                conn.commit()
                log.info("DB миграция -> v%d", i + 1)
        finally:
            conn.close()


def setting_get(key, default=None):
    with _db_lock:
        conn = _db()
        try:
            row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            return row["value"] if row else default
        finally:
            conn.close()


def setting_set(key, value):
    with _db_lock:
        conn = _db()
        try:
            conn.execute("INSERT INTO settings(key,value) VALUES(?,?) "
                         "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         (key, str(value)))
            conn.commit()
        finally:
            conn.close()


def user_get(tg_id):
    with _db_lock:
        conn = _db()
        try:
            row = conn.execute("SELECT * FROM users WHERE tg_id=?", (int(tg_id),)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()


def user_upsert_request(tg_id, username, name, narxoz_username, pwd_enc):
    with _db_lock:
        conn = _db()
        try:
            ex = conn.execute("SELECT tg_id FROM users WHERE tg_id=?", (int(tg_id),)).fetchone()
            if ex:
                conn.execute("UPDATE users SET username=?,name=?,narxoz_username=?,"
                             "narxoz_password_enc=? WHERE tg_id=?",
                             (username, name, narxoz_username, pwd_enc, int(tg_id)))
            else:
                conn.execute("INSERT INTO users(tg_id,username,name,narxoz_username,"
                             "narxoz_password_enc,status,created_at) "
                             "VALUES(?,?,?,?,?,'pending',?)",
                             (int(tg_id), username, name, narxoz_username, pwd_enc,
                              int(time.time())))
            conn.commit()
        finally:
            conn.close()
    return user_get(tg_id)


def user_set_status(tg_id, status):
    with _db_lock:
        conn = _db()
        try:
            conn.execute("UPDATE users SET status=?, approved_at=? WHERE tg_id=?",
                         (status, int(time.time()) if status == "approved" else None,
                          int(tg_id)))
            conn.commit()
        finally:
            conn.close()


def user_delete(tg_id):
    with _db_lock:
        conn = _db()
        try:
            conn.execute("DELETE FROM users WHERE tg_id=?", (int(tg_id),))
            conn.execute("DELETE FROM targets WHERE tg_id=?", (int(tg_id),))
            conn.commit()
        finally:
            conn.close()


def users_list():
    with _db_lock:
        conn = _db()
        try:
            return [dict(r) for r in
                    conn.execute("SELECT tg_id,username,name,status,created_at,approved_at "
                                 "FROM users ORDER BY created_at DESC").fetchall()]
        finally:
            conn.close()


def users_approved_ids():
    with _db_lock:
        conn = _db()
        try:
            return [r["tg_id"] for r in
                    conn.execute("SELECT tg_id FROM users WHERE status='approved'").fetchall()]
        finally:
            conn.close()


def count_approved():
    with _db_lock:
        conn = _db()
        try:
            return conn.execute("SELECT COUNT(*) c FROM users WHERE status='approved'"
                                ).fetchone()["c"]
        finally:
            conn.close()


# --- targets (per tg_id) ---

def load_targets(tg_id):
    with _db_lock:
        conn = _db()
        try:
            return [json.loads(r["data"]) for r in
                    conn.execute("SELECT data FROM targets WHERE tg_id=? ORDER BY rowid",
                                 (int(tg_id),)).fetchall()]
        finally:
            conn.close()


def upsert_target(tg_id, target):
    with _db_lock:
        conn = _db()
        try:
            conn.execute("INSERT INTO targets(id,tg_id,data) VALUES(?,?,?) "
                         "ON CONFLICT(id) DO UPDATE SET data=excluded.data, tg_id=excluded.tg_id",
                         (target["id"], int(tg_id), json.dumps(target, ensure_ascii=False)))
            conn.commit()
        finally:
            conn.close()


def set_target_field(tg_id, tid, **fields):
    with _db_lock:
        conn = _db()
        try:
            row = conn.execute("SELECT data FROM targets WHERE id=? AND tg_id=?",
                               (tid, int(tg_id))).fetchone()
            if not row:
                return
            t = json.loads(row["data"])
            t.update(fields)
            conn.execute("UPDATE targets SET data=? WHERE id=?",
                         (json.dumps(t, ensure_ascii=False), tid))
            conn.commit()
        finally:
            conn.close()


def delete_target(tg_id, tid):
    with _db_lock:
        conn = _db()
        try:
            conn.execute("DELETE FROM targets WHERE id=? AND tg_id=?", (tid, int(tg_id)))
            conn.commit()
        finally:
            conn.close()


# ============================================================
# HTTP low-level (stdlib)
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
# AUTH (per-user login + auto refresh, thread-safe)
# ============================================================

class Auth:
    def __init__(self, username, password, uid="owner"):
        self.username = username
        self.password = password
        self.uid = str(uid)          # namespace для кэша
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
        log.info("Логин: %s (uid=%s)", self.username, self.uid)
        status, body = _request(
            "POST", f"{BASE_URL}/api/auth/sign-in",
            json_body={"username": self.username, "password": self.password},
        )
        if not (200 <= status < 300):
            raise ApiError(status, body)
        token = json.loads(body).get("accessToken")
        if not token:
            raise RuntimeError("Login: accessToken отсутствует")
        self.token = token
        self.exp = self._decode_exp(token)
        return token

    def valid_token(self):
        if not self.token or (self.exp and time.time() > self.exp - 60):
            with self.lock:
                if not self.token or (self.exp and time.time() > self.exp - 60):
                    self.login()
        return self.token

    def call(self, method, url, json_body=None):
        token = self.valid_token()
        try:
            return api_json(method, url, token, json_body)
        except ApiError as e:
            if e.status == 401:
                with self.lock:
                    self.login()
                return api_json(method, url, self.token, json_body)
            raise


AUTH = None       # владелец (env-учётка)
OWNER_ID = None   # числовой Telegram id владельца

_user_auths = {}
_user_auths_lock = threading.Lock()


def get_auth_for(tg_id):
    """Auth для одобренного юзера (или владельца). None — если нет доступа."""
    if OWNER_ID and str(tg_id) == str(OWNER_ID):
        return AUTH
    with _user_auths_lock:
        a = _user_auths.get(int(tg_id))
    if a:
        return a
    rec = user_get(tg_id)
    if not rec or rec["status"] != "approved":
        return None
    a = Auth(rec["narxoz_username"], dec(rec["narxoz_password_enc"]), uid=str(tg_id))
    with _user_auths_lock:
        _user_auths[int(tg_id)] = a
    return a


def drop_user_auth(tg_id):
    with _user_auths_lock:
        _user_auths.pop(int(tg_id), None)
    cache_clear(f"{tg_id}:")


# ============================================================
# TTL-кэш (namespaced по uid)
# ============================================================

CACHE_TTL = float(env("CACHE_TTL", "60"))
_cache = {}
_cache_lock = threading.Lock()
_pool = ThreadPoolExecutor(max_workers=int(env("FETCH_WORKERS", "8")))


def cached(key, producer, ttl=CACHE_TTL):
    now = time.time()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and hit[0] > now:
            return hit[1]
    value = producer()
    with _cache_lock:
        _cache[key] = (now + ttl, value)
    return value


def cache_clear(prefix=""):
    with _cache_lock:
        for k in [k for k in _cache if k.startswith(prefix)]:
            _cache.pop(k, None)


# ============================================================
# METRICS (сервер + запросы) — для админ-мониторинга
# ============================================================

METRICS = {
    "req_total": 0,
    "by_path": defaultdict(lambda: [0, 0]),   # path -> [ok, err]
    "by_user": defaultdict(lambda: {"count": 0, "ok": 0, "err": 0, "last": 0, "name": ""}),
    "recent": deque(maxlen=60),               # (ts, tg_id, name, method, path, status, ms)
    "times": deque(maxlen=3000),              # ts всех запросов (для RPS)
}
_metrics_lock = threading.Lock()
_cpu_prev = [None]


def record_request(tg_id, name, method, path, status, ms):
    ok = 200 <= status < 400
    now = time.time()
    with _metrics_lock:
        METRICS["req_total"] += 1
        p = METRICS["by_path"][path]
        p[0 if ok else 1] += 1
        u = METRICS["by_user"][tg_id]
        u["count"] += 1
        u["ok" if ok else "err"] += 1
        u["last"] = now
        if name:
            u["name"] = name
        METRICS["recent"].append((now, tg_id, name, method, path, status, ms))
        METRICS["times"].append(now)


def request_stats():
    now = time.time()
    with _metrics_lock:
        times = list(METRICS["times"])
        by_path = sorted(([p, v[0], v[1]] for p, v in METRICS["by_path"].items()),
                         key=lambda x: -(x[1] + x[2]))
        by_user = sorted(({"tg_id": k, "name": v["name"], "count": v["count"],
                           "ok": v["ok"], "err": v["err"], "ago": int(now - v["last"])}
                          for k, v in METRICS["by_user"].items()), key=lambda x: -x["count"])
        recent = [{"ago": int(now - ts), "tg_id": tg, "name": nm, "method": mth,
                   "path": pth, "status": st, "ms": ms}
                  for (ts, tg, nm, mth, pth, st, ms) in list(METRICS["recent"])[::-1]]
        total = METRICS["req_total"]
    rps60 = sum(1 for t in times if t > now - 60) / 60.0
    rps10 = sum(1 for t in times if t > now - 10) / 10.0
    return {"total": total, "rps60": round(rps60, 3), "rps10": round(rps10, 3),
            "by_path": by_path, "by_user": by_user, "recent": recent}


def _read_cpu():
    with open("/proc/stat") as f:
        vals = [int(x) for x in f.readline().split()[1:]]
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
    return sum(vals), idle


def cpu_percent():
    try:
        cur = _read_cpu()
    except Exception:
        return None
    prev = _cpu_prev[0]
    _cpu_prev[0] = cur
    if not prev:
        time.sleep(0.12)
        try:
            cur2 = _read_cpu()
        except Exception:
            return None
        _cpu_prev[0] = cur2
        dt, di = cur2[0] - cur[0], cur2[1] - cur[1]
    else:
        dt, di = cur[0] - prev[0], cur[1] - prev[1]
    return round((1 - di / dt) * 100, 1) if dt > 0 else 0.0


def server_metrics():
    out = {"cpu_percent": None, "mem_percent": None, "mem_used_mb": None,
           "mem_total_mb": None, "load": None, "proc_rss_mb": None}
    try:
        info = {}
        with open("/proc/meminfo") as f:
            for line in f:
                k, _, rest = line.partition(":")
                info[k] = int(rest.strip().split()[0])
        total = info["MemTotal"]
        avail = info.get("MemAvailable", info.get("MemFree", 0))
        out["mem_total_mb"] = round(total / 1024)
        out["mem_used_mb"] = round((total - avail) / 1024)
        out["mem_percent"] = round((total - avail) / total * 100, 1)
    except Exception:
        pass
    try:
        with open("/proc/loadavg") as f:
            out["load"] = f.read().split()[:3]
    except Exception:
        pass
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS"):
                    out["proc_rss_mb"] = round(int(line.split()[1]) / 1024)
                    break
    except Exception:
        pass
    out["cpu_percent"] = cpu_percent()
    return out


def metrics_text():
    s = server_metrics()
    r = request_stats()
    up = fmt_dur(time.time() - STATE["start_time"])
    lines = [
        "🖥 СЕРВЕР",
        f"CPU: {s['cpu_percent']}% | RAM: {s['mem_percent']}% "
        f"({s['mem_used_mb']}/{s['mem_total_mb']} МБ)",
        f"Load: {' '.join(s['load']) if s['load'] else '—'} | бот: {s['proc_rss_mb']} МБ",
        f"Аптайм: {up} | циклов: {STATE['checks']}",
        "",
        "📊 ЗАПРОСЫ",
        f"Всего: {r['total']} | RPS 60с: {r['rps60']:.2f} | 10с: {r['rps10']:.2f}",
        "Эндпоинты:",
    ]
    for p, ok, err in r["by_path"][:6]:
        lines.append(f"  {p} — {ok}✓ {err}✗")
    lines.append("Юзеры:")
    for u in r["by_user"][:6]:
        lines.append(f"  {u['name'] or u['tg_id']} — {u['count']} ({u['ok']}✓/{u['err']}✗)")
    return "\n".join(lines)


def metrics_hourly():
    while True:
        time.sleep(3600)
        try:
            m = server_metrics()
            log.info("HOURLY cpu=%s%% mem=%s%% load=%s rps60=%.2f",
                     m["cpu_percent"], m["mem_percent"], m["load"], request_stats()["rps60"])
            if (m["cpu_percent"] or 0) > 85 or (m["mem_percent"] or 0) > 85:
                notify(f"⚠️ Нагрузка: CPU {m['cpu_percent']}%, RAM {m['mem_percent']}%.")
        except Exception as e:
            log.warning("metrics_hourly: %s", e)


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
    "target_status": {},   # "tg_id:target_id" -> строка
}
NOTIFIED = set()           # "tg_id:target_id" — уже слали «есть место»
NOTIFIED_CONF = set()      # "tg_id:target_id" — уже слали «место есть, но конфликт»
STREAM_COUNTS = {}         # (tg_id, subject_id) -> число потоков (для детекта новых)
NNS_LAST = {}              # tg_id -> ts последнего скана новых потоков
AUTH_FAIL = {}             # tg_id -> (until_ts, notified) — кулдаун при неверных кредах


def stkey(tg_id, tid):
    return f"{tg_id}:{tid}"


def fmt_dur(sec):
    sec = int(sec)
    h, m, s = sec // 3600, (sec % 3600) // 60, sec % 60
    if h:
        return f"{h}ч {m}м"
    if m:
        return f"{m}м {s}с"
    return f"{s}с"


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
        _, body = _request(
            "GET", f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates")
        for upd in reversed(json.loads(body).get("result", [])):
            chat = (upd.get("message") or upd.get("edited_message") or {}).get("chat", {})
            if str(chat.get("username", "")).lower() == want:
                _tg_chat_id = str(chat["id"])
                return
    except Exception as e:
        log.warning("getUpdates: %s", e)


def notify_user(chat_id, text):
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
    notify_user(OWNER_ID or _tg_chat_id, text)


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
        {"command": "help", "description": "Помощь"},
    ]
    tg_post("setMyCommands", {"commands": common})
    if OWNER_ID:
        owner = common + [
            {"command": "users", "description": "Список пользователей"},
            {"command": "pending", "description": "Заявки на доступ"},
            {"command": "add", "description": "Одобрить по @username заранее"},
            {"command": "metrics", "description": "Мониторинг: сервер, RPS, запросы"},
            {"command": "broadcast", "description": "Рассылка всем"},
            {"command": "setmax", "description": "Лимит пользователей"},
        ]
        tg_post("setMyCommands",
                {"commands": owner, "scope": {"type": "chat", "chat_id": int(OWNER_ID)}})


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
        "text": "🖥 Открой панель управления:",
        "reply_markup": {"inline_keyboard": [[
            {"text": "Открыть мини-апп", "web_app": {"url": WEBAPP_URL}}]]},
    }
    try:
        _request("POST", f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
                 json_body=payload)
    except Exception as e:
        log.warning("send_app_button: %s", e)


def notify_new_request(tg_id, name, username):
    if not OWNER_ID or not TELEGRAM_BOT_TOKEN:
        return
    payload = {
        "chat_id": str(OWNER_ID),
        "text": f"🆕 Запрос доступа:\n{name or '—'} (@{username or '—'})\nid: {tg_id}",
        "reply_markup": {"inline_keyboard": [[
            {"text": "✅ Одобрить", "callback_data": f"ap:{tg_id}"},
            {"text": "⛔ Заблокировать", "callback_data": f"bl:{tg_id}"}]]},
    }
    try:
        _request("POST", f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
                 json_body=payload)
    except Exception as e:
        log.warning("notify_new_request: %s", e)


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
    notify_user(tg_id, "✅ Доступ одобрен! Открой мини-апп заново (/start).")
    return True, "одобрен"


def admin_block(tg_id):
    if not user_get(tg_id):
        return False, "нет такого юзера"
    user_set_status(tg_id, "blocked")
    drop_user_auth(tg_id)
    notify_user(tg_id, "⛔ Доступ заблокирован.")
    return True, "заблокирован"


def broadcast(text):
    ids = set(users_approved_ids())
    if OWNER_ID:
        ids.add(int(OWNER_ID))
    for uid in ids:
        notify_user(uid, "📢 " + text)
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
    return True, f"@{u} в вайтлисте — одобрю автоматически, когда войдёт."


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
        return "Пусто."
    lines = [f"👥 Пользователи ({len(us)}):"]
    for u in us:
        who = u.get("name") or u.get("username") or u["tg_id"]
        lines.append(f"{u['status']} · {who} · id {u['tg_id']}")
    return "\n".join(lines)


def status_text():
    up = time.time() - STATE["start_time"]
    lines = ["📊 СТАТУС", f"Аптайм: {fmt_dur(up)} | проверок: {STATE['checks']}",
             f"Юзеров одобрено: {count_approved()} / {setting_get('max_users', MAX_USERS_DEFAULT)}",
             f"Ошибок: {STATE['errors_total']} (подряд {STATE['consec_errors']})", "", "🎯 МОИ ЦЕЛИ:"]
    for t in load_targets(OWNER_ID or 0):
        mark = "🟢" if t.get("enabled") else "⚪️"
        mode = "авто" if t.get("auto_register") else "уведомл."
        st = STATE["target_status"].get(stkey(OWNER_ID, t.get("id")), "—")
        lines.append(f"{mark} {t.get('stream_code') or t.get('name')} [{mode}] — {st}")
    if STATE["last_error"]:
        lines.append(f"\nПосл. ошибка: {STATE['last_error']}")
    return "\n".join(lines)


def stats_text():
    up = time.time() - STATE["start_time"]
    rate = STATE["checks"] / (up / 60) if up > 0 else 0
    return "\n".join([
        "📈 АНАЛИТИКА",
        f"Всего проверок: {STATE['checks']} | темп {rate:.1f}/мин",
        f"Юзеров: всего {len(users_list())}, одобрено {count_approved()}",
        f"Ошибок: {STATE['errors_total']} (подряд {STATE['consec_errors']})",
        f"Аптайм: {fmt_dur(up)}",
    ])


def user_status_text(tg_id, status):
    """Короткий статус для обычного юзера (без сети)."""
    if status != "approved":
        return {
            "pending": "⏳ Заявка на рассмотрении — жди одобрения владельца.",
            "blocked": "⛔ Доступ заблокирован.",
            "none": "Нет доступа. Открой /app и отправь заявку (логин+пароль Narxoz).",
        }.get(status, "—")
    ts = load_targets(tg_id)
    if not ts:
        return "✅ Доступ есть. Слежек пока нет — добавь во вкладке «Предметы» (/app)."
    lines = ["✅ Твои слежки:"]
    for t in ts:
        mark = "🟢" if t.get("enabled") else "⚪️"
        mode = "авто" if t.get("auto_register") else "уведомл."
        st = STATE["target_status"].get(stkey(tg_id, t.get("id")), "—")
        lines.append(f"{mark} {t.get('stream_code') or t.get('name')} [{mode}] — {st}")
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
    is_owner = lambda i: OWNER_ID and str(i) == str(OWNER_ID)

    cq = upd.get("callback_query")
    if cq:
        frm = str((cq.get("from") or {}).get("id"))
        d = cq.get("data", "")
        if is_owner(frm) and (d.startswith("ap:") or d.startswith("bl:")):
            tid = d.split(":", 1)[1]
            ok, msg = admin_approve(tid) if d.startswith("ap:") else admin_block(tid)
            tg_answer_callback(cq.get("id"), msg)
            notify(f"{'✅' if ok else '⚠️'} {tid}: {msg}")
        else:
            tg_answer_callback(cq.get("id"), "нет прав")
        return

    msg = upd.get("message") or upd.get("edited_message") or {}
    sender = str((msg.get("from") or {}).get("id") or (msg.get("chat") or {}).get("id"))
    text = (msg.get("text") or "").strip()
    if not text.startswith("/"):
        return
    cmd = text.split()[0].lstrip("/").split("@")[0].lower()
    arg = text.split(" ", 1)[1].strip() if " " in text else ""

    if cmd in ("start", "app"):
        if cmd == "start":
            notify_user(sender, "👋 Привет! Это бот записи на потоки Narxoz.\n"
                                "Открой панель кнопкой ниже. /help — команды.")
        send_app_button(sender)
        return
    if not is_owner(sender):
        rec = user_get(sender)
        status = rec["status"] if rec else "none"
        if cmd == "status":
            notify_user(sender, user_status_text(sender, status))
        elif cmd == "help":
            notify_user(sender,
                "📖 ГАЙД\n"
                "/app — открыть панель. Внутри:\n"
                "• Предметы — потоки предмета (препод, места). Записаться / Авто-запись / Уведомлять. "
                "🟢 текущий поток, 🔴 конфликт по времени (записаться нельзя).\n"
                "• Моё расписание — календарь или список; тап по паре = детали + отмена.\n"
                "• Планировщик — сжатое расписание (Учёба) или максимум выходных/утро-вечер (Работа).\n"
                "• Цели — слежки: «Авто» запишет само, «Уведомл.» просто пришлёт.\n\n"
                "Команды: /app /status /help\n"
                + ("Доступ активен ✅" if status == "approved"
                   else "Пока нет доступа: открой /app и отправь заявку (логин+пароль Narxoz)."))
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
    elif cmd == "broadcast":
        notify(f"Отправлено {broadcast(arg)} юзерам." if arg else "Использование: /broadcast текст")
    elif cmd == "setmax":
        if arg.isdigit():
            setting_set("max_users", arg)
            notify(f"Лимит юзеров: {arg}")
        else:
            notify("Использование: /setmax N")
    elif cmd == "add":
        if arg:
            _ok, m = admin_preapprove(arg)
            notify(m)
        else:
            notify("Использование: /add @username — заранее одобрить по нику")
    elif cmd == "approve":
        ok, m = admin_approve(arg) if arg.isdigit() else (False, "id?")
        notify(f"{arg}: {m}")
    elif cmd == "block":
        ok, m = admin_block(arg) if arg.isdigit() else (False, "id?")
        notify(f"{arg}: {m}")
    elif cmd == "help":
        notify("Владелец:\n/app — мини-апп\n/status /stats\n/metrics — сервер и запросы\n"
               "/users /pending\n/add @username — одобрить по нику заранее\n"
               "/approve <id> /block <id>\n/broadcast <текст>\n/setmax <N>")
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


# ============================================================
# NARXOZ API helpers (per-user auth)
# ============================================================

def norm(s):
    if s is None:
        return ""
    return re.sub(r"\s+", " ", str(s).replace(" ", " ")).strip().lower()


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
    return (f"{BASE_URL}/api/individual-curriculums/{t['curriculum_id']}"
            f"/curriculum/academic-streams?"
            + urllib.parse.urlencode({
                "subjectId": t["subject_id"],
                "studyYearsId": t["study_years_id"],
                "period": t.get("period") or 1,
            }))


def _fetch_streams_raw(auth, t):
    data = auth.call("GET", streams_url(t))
    return data if isinstance(data, list) else (data.get("content") or [])


def fetch_streams(auth, t, fresh=False):
    key = f"{auth.uid}:streams:{t['subject_id']}"
    if fresh:
        streams = _fetch_streams_raw(auth, t)
        with _cache_lock:
            _cache[key] = (time.time() + CACHE_TTL, streams)
        return streams
    return cached(key, lambda: _fetch_streams_raw(auth, t))


def fetch_all_streams(auth, subjects):
    return list(_pool.map(lambda s: (s, fetch_streams(auth, s)), subjects))


def _all_subjects_raw(auth):
    curriculums = auth.call("GET", f"{BASE_URL}/api/individual-curriculums")

    def subjects_of(cur):
        cid = cur["id"]
        rows = auth.call("GET", f"{BASE_URL}/api/individual-curriculums/{cid}/subjects")
        out = []
        for row in rows:
            subj = row.get("subject") or {}
            name = subj.get("nameRu") or subj.get("nameEn") or subj.get("nameKz") or ""
            out.append({
                "curriculum_id": cid, "icsid": row["id"], "subject_id": row["subjectId"],
                "study_years_id": row["studyYearsId"], "period": row.get("studyPeriod") or 1,
                "name": name, "current_stream_id": row.get("academicStreamId"),
                "current_stream_code": (row.get("academicStream") or {}).get("code"),
            })
        return out

    result = []
    for part in _pool.map(subjects_of, curriculums):
        result.extend(part)
    return result


def all_subjects(auth):
    return cached(f"{auth.uid}:subjects", lambda: _all_subjects_raw(auth))


def matches_fuzzy(stream, t):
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
        ok = any(norm(day) == want_day and tt == wt and norm(room) == want_room
                 and (not want_bld or want_bld in norm(bld))
                 for (day, tt, room, bld) in slots)
        if not ok:
            return False
    return True


def pick_stream(streams, t):
    if t.get("stream_id"):
        for s in streams:
            if s.get("id") == t["stream_id"]:
                return s
        return None
    if t.get("match") == "fuzzy":
        ms = [s for s in streams if matches_fuzzy(s, t)]
        return ms[0] if len(ms) == 1 else None
    code = norm(t.get("stream_code"))
    ms = [s for s in streams if norm(s.get("code")) == code]
    return ms[0] if ms else None


def unselect(auth, icsid):
    auth.call("PUT", f"{BASE_URL}/api/individual-curriculums/unselect-stream?"
              + urllib.parse.urlencode({"individualCurriculumSubjectId": icsid}))


def register(auth, curriculum_id, academic_stream_id):
    auth.call("PUT", f"{BASE_URL}/api/individual-curriculums/{curriculum_id}/register?"
              + urllib.parse.urlencode({
                  "academicStreamId": academic_stream_id,
                  "systemCalendarEventTypeId": SYSTEM_CALENDAR_EVENT_TYPE_ID}))


def subject_current_stream(auth, curriculum_id, icsid):
    """academicStreamId, на который юзер сейчас записан по предмету (или None)."""
    try:
        for r in auth.call("GET", f"{BASE_URL}/api/individual-curriculums/{curriculum_id}/subjects"):
            if r.get("id") == icsid:
                return r.get("academicStreamId")
    except Exception as e:
        log.warning("subject_current_stream: %s", e)
    return None


def grab_stream(auth, icsid, curriculum_id, new_id, old_id, label):
    with auth.lock:  # на юзера: не даём двум записям пересечься
        # снимаемся с текущего ТОЛЬКО если он есть (иначе unselect -> 500 "id must not be null")
        if old_id:
            log.warning("[%s] СНИМАЮСЬ (icsid=%s)", auth.uid, icsid)
            try:
                unselect(auth, icsid)
            except ApiError as e:
                log.warning("[%s] unselect не удался (%s) — продолжаю к register", auth.uid, e.status)
        log.warning("[%s] РЕГИСТРИРУЮ %s (%s)", auth.uid, label, new_id)
        try:
            register(auth, curriculum_id, new_id)
        except ApiError as e:
            if old_id:
                try:
                    register(auth, curriculum_id, old_id)
                    return False, (f"Регистрация на {label} не прошла ({e.status}). "
                                   f"Вернулся в старый поток.")
                except ApiError as e2:
                    return False, (f"❗️СРОЧНО: не записался на {label} и не вернулся "
                                   f"в старый ({e2.status}). Проверь вручную!")
            return False, f"Регистрация на {label} не прошла ({e.status})."
        # ПОДТВЕРЖДЕНИЕ: реально ли встал нужный поток
        actual = subject_current_stream(auth, curriculum_id, icsid)
        cache_clear(f"{auth.uid}:")
        if actual == new_id:
            return True, f"Зарегистрирован на {label}."
        return False, (f"Сервер принял запрос ({label}), но регистрация НЕ подтвердилась "
                       f"(сейчас поток: {actual or 'нет'}). Проверь на сайте вручную.")


# ============================================================
# MONITOR
# ============================================================

def nns_enabled(tg_id):
    return setting_get(f"newstreams:{tg_id}", "1") != "0"


def nns_set(tg_id, on):
    setting_set(f"newstreams:{tg_id}", "1" if on else "0")


def scan_new_streams(auth, tg_id):
    """Раз в NEWSTREAM_SCAN сек: если по любому предмету стало больше потоков — уведомить.
    Первый скан только запоминает базу (без спама)."""
    if not nns_enabled(tg_id):
        return
    now = time.time()
    if now - NNS_LAST.get(tg_id, 0) < NEWSTREAM_SCAN:
        return
    NNS_LAST[tg_id] = now
    for s, streams in fetch_all_streams(auth, all_subjects(auth)):
        key = (tg_id, s["subject_id"])
        cnt = len(streams)
        prev = STREAM_COUNTS.get(key)
        STREAM_COUNTS[key] = cnt
        if prev is not None and cnt > prev:
            notify_user(tg_id, f"🆕 По предмету «{s['name']}» добавились потоки: "
                               f"было {prev}, стало {cnt}. Открой /app, чтобы посмотреть.")


def process_target(auth, tg_id, t):
    tid = t.get("id")
    k = stkey(tg_id, tid)
    streams = fetch_streams(auth, t, fresh=True)

    # цель на ПРЕДМЕТ: уведомить, как только появится ЛЮБОЙ поток
    if t.get("kind") == "subject":
        if streams:
            STATE["target_status"][k] = f"потоки появились: {len(streams)}"
            notify_user(tg_id, f"🔔 У предмета «{t.get('name')}» появились потоки "
                               f"({len(streams)})! Открой /app, чтобы выбрать и записаться.")
            set_target_field(tg_id, tid, enabled=False)
        else:
            STATE["target_status"][k] = "потоков ещё нет"
        return

    s = pick_stream(streams, t)
    if s is None:
        STATE["target_status"][k] = "поток не открыт"
        NOTIFIED.discard(k)
        NOTIFIED_CONF.discard(k)
        return
    students, capacity, free = stream_seats(s)
    STATE["target_status"][k] = f"{students}/{capacity} своб.{free}"

    if s["id"] == t.get("current_stream_id"):
        STATE["target_status"][k] = f"записан ✓ ({students}/{capacity})"
        if t.get("enabled"):
            set_target_field(tg_id, tid, enabled=False)
            notify_user(tg_id, f"✅ Уже записан на {t.get('stream_code') or t.get('name')}.")
        return

    if free <= 0:
        NOTIFIED.discard(k)
        NOTIFIED_CONF.discard(k)
        return

    label = t.get("stream_code") or s.get("code") or t.get("name")
    # конфликт по времени с другими записями -> зарегистрироваться нельзя
    conf = conflict_names(_slot_minutes(schedule_slots(s)), user_busy(auth, t.get("subject_id")))
    if conf:
        STATE["target_status"][k] = f"место есть, но конфликт: {', '.join(conf)}"
        if k not in NOTIFIED_CONF:
            NOTIFIED_CONF.add(k)
            notify_user(tg_id, f"🔔 Есть место: {label} (своб.{free}), но КОНФЛИКТ по времени с: "
                               f"{', '.join(conf)} — записаться нельзя. Освободи это время в /app "
                               f"(если это для друга — пусть освободит у себя).")
        return
    NOTIFIED_CONF.discard(k)   # конфликт исчез -> при новом конфликте уведомим снова

    if t.get("auto_register"):
        notify_user(tg_id, f"🎯 Есть место: {label} (своб.{free}). Регистрирую...")
        ok, message = grab_stream(auth, t["icsid"], t["curriculum_id"], s["id"],
                                  t.get("current_stream_id"), label)
        notify_user(tg_id, ("✅ " if ok else "⚠️ ") + message)
        if ok:
            set_target_field(tg_id, tid, enabled=False, current_stream_id=s["id"])
            STATE["target_status"][k] = "записан ✓"
    elif k not in NOTIFIED:
        NOTIFIED.add(k)
        notify_user(tg_id, f"🔔 Появилось место: {label} ({students}/{capacity}, своб.{free}).\n"
                           f"Открой мини-апп чтобы записаться: /app")


# ============================================================
# MINI APP API
# ============================================================

_throttle = {}          # tg_id -> last_ts (анти-DoS на дорогие незащищённые вызовы)
_throttle_lock = threading.Lock()


def _throttle_hit(tg_id, window=15.0):
    now = time.time()
    with _throttle_lock:
        last = _throttle.get(tg_id, 0)
        _throttle[tg_id] = now
        if len(_throttle) > 5000:      # не растём безгранично
            _throttle.clear()
    return now - last < window


def verify_init_data(init_data):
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


def api_streams(auth, q):
    t = {"curriculum_id": q["curriculum_id"][0], "subject_id": q["subject_id"][0],
         "study_years_id": q["study_years_id"][0], "period": q.get("period", ["1"])[0]}
    busy = user_busy(auth, t["subject_id"])
    out = []
    for s in fetch_streams(auth, t):
        students, capacity, free = stream_seats(s)
        conf = conflict_names(_slot_minutes(schedule_slots(s)), busy)
        out.append({"id": s.get("id"), "code": s.get("code"), "teacher": teacher_name(s),
                    "slots": [f"{day} {tt} · {room}" for (day, tt, room, _b) in schedule_slots(s)],
                    "students": students, "capacity": capacity, "free": free,
                    "conflict": bool(conf), "conflict_with": conf})
    return out


def api_my(auth):
    subjects = all_subjects(auth)
    registered = [s for s in subjects if s.get("current_stream_id")]
    streams_by_subj = {s["subject_id"]: st for s, st in fetch_all_streams(auth, registered)}
    out = []
    for s in subjects:
        item = {"name": s["name"], "subject_id": s["subject_id"],
                "curriculum_id": s["curriculum_id"], "icsid": s["icsid"],
                "code": s.get("current_stream_code"),
                "stream_id": s.get("current_stream_id"), "teacher": "",
                "slots": [], "building": "", "students": 0, "capacity": 0, "free": 0,
                "registered": bool(s.get("current_stream_id"))}
        if s.get("current_stream_id"):
            cur = next((x for x in streams_by_subj.get(s["subject_id"], [])
                        if x.get("id") == s["current_stream_id"]), None)
            if cur:
                item["teacher"] = teacher_name(cur)
                item["students"], item["capacity"], item["free"] = stream_seats(cur)
                slots = schedule_slots(cur)
                item["slots"] = [{"day": day, "time": tt, "room": room, "building": bld}
                                 for (day, tt, room, bld) in slots]
                item["building"] = next((b for (_d, _t, _r, b) in slots if b), "")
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


def user_busy(auth, exclude_subject_id):
    """Занятые интервалы юзера (по текущим записям, кроме указанного предмета).
    -> [(day, start, end, subject_name), ...]. Данные из кэша — дёшево."""
    out = []
    reg = [s for s in all_subjects(auth)
           if s.get("current_stream_id") and s["subject_id"] != exclude_subject_id]
    for s, streams in fetch_all_streams(auth, reg):
        cur = next((x for x in streams if x.get("id") == s["current_stream_id"]), None)
        if cur:
            for (d, st, e) in _slot_minutes(schedule_slots(cur)):
                out.append((d, st, e, s["name"]))
    return out


def conflict_names(slots_min, busy):
    """С кем из текущих записей пересекается по времени (имена предметов)."""
    names = set()
    for (d1, s1, e1) in slots_min:
        for (d2, s2, e2, name) in busy:
            if d1 == d2 and s1 < e2 and s2 < e1:
                names.add(name)
    return sorted(names)


WEEKDAYS = {"MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY"}


WEEKEND = {"SATURDAY", "SUNDAY"}


def _cand_pref(c, profile, when):
    """Меньше = лучше. Порядок кандидатов, чтобы первое решение уже было хорошим."""
    days = set(d for (d, _s, _e) in c["m"])
    first = min((s for (_d, s, _e) in c["m"]), default=0)
    if profile == "work":
        if days and days <= WEEKEND:
            return (0, first)
        wd = [(s, e) for (d, s, e) in c["m"] if d in WEEKDAYS]
        good = (all(s >= 16 * 60 for (s, _e) in wd) if when == "evening"
                else all(e <= 13 * 60 for (_s, e) in wd))
        return (1 if good else 2, len(days))
    return (len(days), first)   # study: меньше дней, затем раньше


def _gaps(days):
    """Суммарные «окна» внутри дней (для компактности)."""
    total = 0
    for iv in days.values():
        iv = sorted(iv)
        total += (iv[-1][1] - iv[0][0]) - sum(e - s for (s, e) in iv)
    return total


def api_plan(auth, profile, when="morning"):
    """Подбор расписания по ВСЕМ потокам (не только свободным).
    study — минимум учебных дней (максимум выходных) + компактно;
    work — максимум суббота/воскресенье, будни только утром/вечером (по выбору).
    Возвращает предложение с параметрами предмета (можно записаться/следить)."""
    MAXC = 8
    cand_lists = []
    for s, streams in fetch_all_streams(auth, all_subjects(auth)):
        sp = {"name": s["name"], "curriculum_id": s["curriculum_id"], "icsid": s["icsid"],
              "subject_id": s["subject_id"], "study_years_id": s["study_years_id"],
              "period": s["period"], "current_stream_id": s.get("current_stream_id")}
        cands = []
        for x in streams:
            m = _slot_minutes(schedule_slots(x))
            if not m:
                continue
            _st, _cap, free = stream_seats(x)
            cands.append({"subject": s["name"], "sp": sp, "code": x.get("code"),
                          "teacher": teacher_name(x), "stream_id": x.get("id"), "free": free,
                          "current": x.get("id") == s.get("current_stream_id"), "m": m})
        if cands:
            cands.sort(key=lambda c: _cand_pref(c, profile, when))
            cand_lists.append(cands[:MAXC])

    order = sorted(cand_lists, key=len)
    best = {"score": None}
    nodes = [0]
    CAP = 40000
    deadline = time.time() + 2.5

    def score(chosen):
        placed = [c for c in chosen if c]
        unplaced = len(chosen) - len(placed)
        days = {}
        for c in placed:
            for (d, s, e) in c["m"]:
                days.setdefault(d, []).append((s, e))
        used = set(days)
        sc = -100000 * unplaced
        if profile == "work":
            wd = used & WEEKDAYS
            sc -= 3000 * len(wd)
            for d in wd:
                for (s, e) in days[d]:
                    ok = (s >= 16 * 60) if when == "evening" else (e <= 13 * 60)
                    if not ok:
                        sc -= 500
        else:
            sc -= 3000 * len(used)       # минимум дней -> максимум выходных
            sc -= _gaps(days) // 15      # затем компактность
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
        bt(i + 1, chosen + [None], occupied)

    bt(0, [], [])

    def fmt(m):
        return sorted(f"{d} {s // 60:02d}:{s % 60:02d}-{e // 60:02d}:{e % 60:02d}"
                      for (d, s, e) in m)

    assignment = []
    for i, cand in enumerate(best.get("chosen", [])):
        if cand:
            item = {"subject": cand["subject"], "code": cand["code"],
                    "teacher": cand["teacher"], "stream_id": cand["stream_id"],
                    "current": cand["current"], "free": cand["free"], "slots": fmt(cand["m"])}
            item.update(cand["sp"])
            assignment.append(item)
        else:
            assignment.append({"unplaced": True, "subject": order[i][0]["subject"]})
    _sc, unplaced, days = best.get("meta", (0, 0, []))
    return {"profile": profile, "when": when, "assignment": assignment, "days": days,
            "days_off": max(0, 6 - len([d for d in days if d != "SUNDAY"])),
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
        p = getattr(self, "_upath", "")
        if p.startswith("/api/"):   # считаем только осмысленные API-запросы
            try:
                record_request(getattr(self, "_tg", None), getattr(self, "_name", ""),
                               getattr(self, "_method", ""), p, code,
                               int((time.time() - getattr(self, "_t0", time.time())) * 1000))
            except Exception:
                pass

    def _ctx(self):
        user = verify_init_data(self.headers.get("X-Init-Data", ""))
        if not user:
            return None
        tg_id = user.get("id")
        self._tg = tg_id
        self._name = user.get("first_name") or user.get("username") or ""
        is_owner = OWNER_ID and str(tg_id) == str(OWNER_ID)
        rec = None if is_owner else user_get(tg_id)
        status = "approved" if is_owner else (rec["status"] if rec else "none")
        return {"tg_id": tg_id, "user": user, "status": status, "admin": bool(is_owner)}

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(length) or b"{}") if length else {}

    # ---- GET ----
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        self._t0 = time.time(); self._method = "GET"; self._upath = u.path
        if u.path in ("/", "/index.html"):
            try:
                html = (BASE_DIR / "miniapp.html").read_bytes()
            except OSError:
                html = b"<h1>miniapp.html not found</h1>"
            return self._send(200, raw=html, ctype="text/html; charset=utf-8")
        if u.path == "/health":
            return self._send(200, {"ok": True})
        if not u.path.startswith("/api/"):
            return self._send(404, {"error": "not found"})

        ctx = self._ctx()
        if not ctx:
            return self._send(401, {"error": "unauthorized"})
        q = urllib.parse.parse_qs(u.query)
        try:
            if u.path == "/api/me":
                out = {"status": ctx["status"], "admin": ctx["admin"],
                       "name": ctx["user"].get("first_name"),
                       "notify_new_streams": nns_enabled(ctx["tg_id"])}
                if ctx["admin"]:
                    out["max_users"] = int(setting_get("max_users", MAX_USERS_DEFAULT))
                    out["approved"] = count_approved()
                return self._send(200, out)
            if u.path == "/api/admin/users":
                if not ctx["admin"]:
                    return self._send(403, {"error": "forbidden"})
                return self._send(200, {"users": users_list(),
                                        "max_users": int(setting_get("max_users", MAX_USERS_DEFAULT)),
                                        "approved": count_approved(),
                                        "preapproved": preapproved_list()})
            if u.path == "/api/admin/metrics":
                if not ctx["admin"]:
                    return self._send(403, {"error": "forbidden"})
                return self._send(200, {"server": server_metrics(), "requests": request_stats(),
                                        "uptime": fmt_dur(time.time() - STATE["start_time"]),
                                        "checks": STATE["checks"]})
            # --- дальше нужен approved + рабочий auth ---
            if ctx["status"] != "approved":
                return self._send(403, {"error": "not_approved", "status": ctx["status"]})
            auth = get_auth_for(ctx["tg_id"])
            if not auth:
                return self._send(403, {"error": "not_approved", "status": ctx["status"]})
            if u.path == "/api/subjects":
                return self._send(200, {"subjects": all_subjects(auth)})
            if u.path == "/api/streams":
                return self._send(200, {"streams": api_streams(auth, q)})
            if u.path == "/api/my":
                return self._send(200, {"items": api_my(auth)})
            if u.path == "/api/plan":
                return self._send(200, api_plan(auth, q.get("profile", ["study"])[0],
                                                q.get("when", ["morning"])[0]))
            if u.path == "/api/targets":
                return self._send(200, {"targets": load_targets(ctx["tg_id"]),
                                        "status": STATE["target_status"],
                                        "prefix": f"{ctx['tg_id']}:"})
        except Exception as e:
            log.warning("API GET %s: %s", u.path, e)
            return self._send(500, {"error": str(e)})
        return self._send(404, {"error": "not found"})

    # ---- POST ----
    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        self._t0 = time.time(); self._method = "POST"; self._upath = u.path
        if not u.path.startswith("/api/"):
            return self._send(404, {"error": "not found"})
        ctx = self._ctx()
        if not ctx:
            return self._send(401, {"error": "unauthorized"})
        try:
            body = self._body()
            tg_id = ctx["tg_id"]

            if u.path == "/api/request-access":
                if ctx["status"] == "blocked":
                    return self._send(403, {"error": "blocked"})
                nu = (body.get("narxoz_username") or "").strip()
                np = body.get("narxoz_password") or ""
                if not nu or not np:
                    return self._send(400, {"error": "need_credentials"})
                # анти-DoS: не чаще раза в 6с (армим только реальную проверку логина)
                if _throttle_hit(tg_id, 6):
                    return self._send(429, {"error": "too_many"})
                try:
                    Auth(nu, np, uid=str(tg_id)).login()   # проверяем, что логин рабочий
                except ApiError as e:
                    bad = e.status in (400, 401, 403, 404)
                    return self._send(400 if bad else 503,
                                      {"error": "bad_credentials" if bad else "narxoz_busy"})
                except RuntimeError:
                    return self._send(400, {"error": "bad_credentials"})
                except Exception:
                    return self._send(503, {"error": "narxoz_busy"})
                name = body.get("name") or ctx["user"].get("first_name")
                uname = ctx["user"].get("username")
                rec = user_upsert_request(tg_id, uname, name, nu, enc(np))
                drop_user_auth(tg_id)
                if (rec and rec["status"] == "approved") or maybe_auto_approve(tg_id, uname):
                    return self._send(200, {"ok": True, "status": "approved"})
                notify_new_request(tg_id, name, uname)
                return self._send(200, {"ok": True, "status": "pending"})

            # ---- admin ----
            if u.path.startswith("/api/admin/"):
                if not ctx["admin"]:
                    return self._send(403, {"error": "forbidden"})
                if u.path == "/api/admin/approve":
                    ok, m = admin_approve(body["tg_id"])
                    return self._send(200, {"ok": ok, "message": m})
                if u.path == "/api/admin/block":
                    ok, m = admin_block(body["tg_id"])
                    return self._send(200, {"ok": ok, "message": m})
                if u.path == "/api/admin/delete":
                    user_delete(body["tg_id"])
                    drop_user_auth(body["tg_id"])
                    return self._send(200, {"ok": True})
                if u.path == "/api/admin/setmax":
                    setting_set("max_users", int(body["max_users"]))
                    return self._send(200, {"ok": True})
                if u.path == "/api/admin/broadcast":
                    n = broadcast((body.get("text") or "").strip())
                    return self._send(200, {"ok": True, "sent": n})
                if u.path == "/api/admin/preapprove":
                    ok, m = admin_preapprove(body.get("username", ""))
                    return self._send(200, {"ok": ok, "message": m})
                if u.path == "/api/admin/preapprove_remove":
                    preapproved_remove((body.get("username", "")).lstrip("@").strip().lower())
                    return self._send(200, {"ok": True})

            # ---- всё остальное: только approved ----
            if ctx["status"] != "approved":
                return self._send(403, {"error": "not_approved", "status": ctx["status"]})
            auth = get_auth_for(tg_id)
            if not auth:
                return self._send(403, {"error": "not_approved", "status": ctx["status"]})

            if u.path == "/api/register":
                # проверка конфликта ДО снятия с текущего (иначе останемся без потока)
                if body.get("subject_id"):
                    ts = {"curriculum_id": body["curriculum_id"], "subject_id": body["subject_id"],
                          "study_years_id": body.get("study_years_id"),
                          "period": body.get("period", 1)}
                    cand = next((x for x in fetch_streams(auth, ts)
                                 if x.get("id") == body["stream_id"]), None)
                    conf = conflict_names(_slot_minutes(schedule_slots(cand)) if cand else [],
                                          user_busy(auth, body["subject_id"]))
                    if conf:
                        return self._send(200, {"ok": False, "conflict": True,
                            "message": "Конфликт по времени с: " + ", ".join(conf)
                                       + ". Сначала освободи это время."})
                ok, message = grab_stream(auth, body["icsid"], body["curriculum_id"],
                                          body["stream_id"], body.get("old_stream_id"),
                                          body.get("label") or body["stream_id"])
                notify_user(tg_id, ("✅ " if ok else "⚠️ ") + message)
                return self._send(200, {"ok": ok, "message": message})
            if u.path == "/api/unselect":
                with auth.lock:
                    unselect(auth, body["icsid"])
                    cache_clear(f"{auth.uid}:")
                notify_user(tg_id, "🗑 Запись на потоке отменена.")
                return self._send(200, {"ok": True})
            if u.path == "/api/targets":
                tid = uuid.uuid4().hex[:8]
                kind = body.get("kind", "stream")
                target = {"id": tid, "kind": kind, "enabled": True,
                          "match": "subject" if kind == "subject" else "id",
                          "auto_register": (kind == "stream"
                                            and bool(body.get("auto_register", True)))}
                for key in ("name", "curriculum_id", "icsid", "subject_id", "study_years_id",
                            "period", "current_stream_id", "stream_id", "stream_code"):
                    target[key] = body.get(key)
                upsert_target(tg_id, target)
                return self._send(200, {"ok": True, "id": tid})
            if u.path == "/api/targets/toggle":
                set_target_field(tg_id, body["id"], enabled=bool(body.get("enabled")))
                return self._send(200, {"ok": True})
            if u.path == "/api/targets/mode":
                set_target_field(tg_id, body["id"], auto_register=bool(body.get("auto_register")))
                return self._send(200, {"ok": True})
            if u.path == "/api/targets/delete":
                delete_target(tg_id, body["id"])
                NOTIFIED.discard(stkey(tg_id, body["id"]))
                NOTIFIED_CONF.discard(stkey(tg_id, body["id"]))
                STATE["target_status"].pop(stkey(tg_id, body["id"]), None)
                return self._send(200, {"ok": True})
            if u.path == "/api/settings":
                if "notify_new_streams" in body:
                    nns_set(tg_id, bool(body["notify_new_streams"]))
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
# OWNER: сид дефолтной цели + миграция targets.json
# ============================================================

def migrate_targets_json():
    if not OWNER_ID or not TARGETS_FILE.exists():
        return
    if load_targets(OWNER_ID):
        return
    try:
        for t in json.loads(TARGETS_FILE.read_text(encoding="utf-8")):
            if t.get("id"):
                upsert_target(OWNER_ID, t)
        log.info("targets.json импортирован в БД для владельца.")
    except Exception as e:
        log.warning("migrate_targets_json: %s", e)


def seed_default_target():
    if not OWNER_ID:
        return
    if any(t.get("id") == "default" for t in load_targets(OWNER_ID)):
        return
    want = norm(TARGET_SUBJECT)
    subj = next((s for s in all_subjects(AUTH) if want and want in norm(s["name"])), None)
    if not subj:
        log.warning("Дефолтная цель: предмет '%s' не найден.", TARGET_SUBJECT)
        return
    upsert_target(OWNER_ID, {
        "id": "default", "name": subj["name"], "curriculum_id": subj["curriculum_id"],
        "icsid": subj["icsid"], "subject_id": subj["subject_id"],
        "study_years_id": subj["study_years_id"], "period": subj["period"],
        "current_stream_id": subj["current_stream_id"], "stream_id": None,
        "stream_code": TARGET_CODE, "teacher": TARGET_TEACHER, "day": TARGET_DAY,
        "times": TARGET_TIMES, "room": TARGET_ROOM, "building": TARGET_BUILDING,
        "match": "fuzzy", "auto_register": True, "enabled": True,
    })
    log.info("Дефолтная цель заведена: %s (%s)", subj["name"], TARGET_CODE)


# ============================================================
# MAIN LOOP
# ============================================================

def monitored_user_ids():
    ids = []
    if OWNER_ID:
        ids.append(int(OWNER_ID))
    for uid in users_approved_ids():
        if uid not in ids:
            ids.append(uid)
    return ids


def main():
    global AUTH, OWNER_ID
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
    OWNER_ID = ADMIN_ID or (_tg_chat_id if str(_tg_chat_id).lstrip("-").isdigit() else None)

    AUTH = Auth(USERNAME, PASSWORD, uid=str(OWNER_ID or "owner"))
    AUTH.login()
    migrate_targets_json()
    seed_default_target()
    set_bot_commands()
    start_http_server()
    threading.Thread(target=metrics_hourly, daemon=True).start()

    notify("🤖 Бот запущен (мультиюзер).\nВладелец: /app /status /users /broadcast /setmax /help")

    while True:
        STATE["checks"] += 1
        check = STATE["checks"]
        try:
            active = 0
            uids = [u for u in monitored_user_ids() if AUTH_FAIL.get(u, (0, 0))[0] < time.time()]
            for idx, uid in enumerate(uids):
                auth = get_auth_for(uid)
                if not auth:
                    continue
                try:
                    targets = [t for t in load_targets(uid) if t.get("enabled")]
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
                            notify_user(uid, "⚠️ Не смог войти в Narxoz (логин/пароль устарел?). "
                                             "Обнови данные: /app → «Вход». Пауза 15 мин.")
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
    except Exception as e:
        log.exception("Критическая ошибка: %s", e)
        notify(f"❗️Бот упал: {e}")
