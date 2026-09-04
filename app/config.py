"""
Ядро: конфиг (.env), константы, логирование, шифрование (Fernet),
общий пул потоков, разделяемое runtime-состояние и мелкие утилиты.
Ниже всех остальных модулей — импортируется всеми, сам не импортирует их.
"""

import base64
import logging
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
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


load_dotenv(BASE_DIR / ".env")          # app/.env, если есть
load_dotenv(BASE_DIR.parent / ".env")   # .env в корне репозитория (локальный запуск)


def env(name, default=None):
    value = os.environ.get(name)
    return value if value not in (None, "") else default


BASE_URL = env("NARXOZ_BASE_URL", "https://du.narxoz.kz")

USERNAME = env("NARXOZ_USERNAME")           # учётка владельца (админа)
PASSWORD = env("NARXOZ_PASSWORD")

TELEGRAM_BOT_TOKEN = env("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = env("TELEGRAM_CHAT_ID", "@dake_ku")
ADMIN_ID = env("ADMIN_ID")                   # можно задать явно; иначе — из chat_id

SYSTEM_CALENDAR_EVENT_TYPE_ID = env(
    "SYSTEM_CALENDAR_EVENT_TYPE_ID", "e9de64d5-9cc2-4d52-9c2f-5aaf3b54ab22"
)
ADD_DROP_EVENT_TYPE_ID = env(
    "ADD_DROP_EVENT_TYPE_ID", SYSTEM_CALENDAR_EVENT_TYPE_ID
)

CHECK_INTERVAL = float(env("CHECK_INTERVAL", "20"))   # щадящий к Narxoz
HTTP_TIMEOUT = float(env("HTTP_TIMEOUT", "20"))
USER_PAUSE = float(env("USER_PAUSE", "0.5"))          # пауза между юзерами в цикле
NEWSTREAM_SCAN = float(env("NEWSTREAM_SCAN", "180"))  # как часто сканить новые потоки, сек
MAX_USERS_DEFAULT = env("MAX_USERS", "20")
CACHE_TTL = float(env("CACHE_TTL", "60"))
TZ_OFFSET = float(env("TZ_OFFSET", "5"))      # Казахстан = UTC+5; крутится под свой сервер
REMIND_MIN = int(env("REMIND_MIN", "15"))     # за сколько минут напоминать о паре
SCHED_TTL = float(env("SCHED_TTL", "1800"))   # кэш расписания для напоминаний

# ============================================================
# РОЛИ И СИСТЕМА ПРАВ (RBAC)
# ============================================================

ROLES = {
    "owner": {"title": "Владелец", "badge": "👑 Owner", "level": 100},
    "admin": {"title": "Администратор", "badge": "🛡 Admin", "level": 80},
    "support": {"title": "Поддержка", "badge": "🎧 Support", "level": 50},
    "vip": {"title": "VIP Студент", "badge": "⭐ VIP", "level": 30},
    "student": {"title": "Студент", "badge": "🎓 Студент", "level": 10},
    "restricted": {"title": "Ограниченный", "badge": "🔒 Гость", "level": 0},
}

ROLE_DEFAULTS = {
    "owner": {
        "can_autoreg": True, "can_watch": True, "can_add_drop": True, "can_plan": True,
        "can_support": True, "max_targets": 50, "fast_check": True, "manage_users": True,
        "manage_settings": True, "manage_broadcast": True, "manage_tickets": True, "manage_roles": True
    },
    "admin": {
        "can_autoreg": True, "can_watch": True, "can_add_drop": True, "can_plan": True,
        "can_support": True, "max_targets": 30, "fast_check": True, "manage_users": True,
        "manage_settings": True, "manage_broadcast": True, "manage_tickets": True, "manage_roles": True
    },
    "support": {
        "can_autoreg": True, "can_watch": True, "can_add_drop": True, "can_plan": True,
        "can_support": True, "max_targets": 10, "fast_check": False, "manage_users": False,
        "manage_settings": False, "manage_broadcast": False, "manage_tickets": True, "manage_roles": False
    },
    "vip": {
        "can_autoreg": True, "can_watch": True, "can_add_drop": True, "can_plan": True,
        "can_support": True, "max_targets": 20, "fast_check": True, "manage_users": False,
        "manage_settings": False, "manage_broadcast": False, "manage_tickets": False, "manage_roles": False
    },
    "student": {
        "can_autoreg": True, "can_watch": True, "can_add_drop": True, "can_plan": True,
        "can_support": True, "max_targets": 5, "fast_check": False, "manage_users": False,
        "manage_settings": False, "manage_broadcast": False, "manage_tickets": False, "manage_roles": False
    },
    "restricted": {
        "can_autoreg": False, "can_watch": False, "can_add_drop": False, "can_plan": False,
        "can_support": True, "max_targets": 0, "fast_check": False, "manage_users": False,
        "manage_settings": False, "manage_broadcast": False, "manage_tickets": False, "manage_roles": False
    },
}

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

import collections

RECENT_LOGS = collections.deque(maxlen=1000)


class MemoryLogHandler(logging.Handler):
    def emit(self, record):
        try:
            RECENT_LOGS.append({
                "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(record.created)),
                "level": record.levelname,
                "msg": record.getMessage()
            })
        except Exception:
            pass


_mem_handler = MemoryLogHandler()
_handlers = [logging.StreamHandler(sys.stdout), _mem_handler]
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
# ОБЩИЙ ПУЛ ПОТОКОВ
# ============================================================

_pool = ThreadPoolExecutor(max_workers=int(env("FETCH_WORKERS", "16")))


# ============================================================
# RUNTIME STATE (мутируется на месте; AUTH/OWNER_ID пере-присваиваются в main)
# ============================================================

AUTH = None       # владелец (env-учётка) — устанавливается в main()
OWNER_ID = None   # числовой Telegram id владельца — устанавливается в main()
REG_CLOSED = False   # режим календаря: регистрация закрыта, Narxoz не опрашиваем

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
STREAM_SEEN = {}           # (tg_id, subject_id) -> set(stream_id) — какие потоки уже видели
SLOT_SIG = {}              # (tg_id, stream_id) -> число пар (для детекта добавленных пар)
NNS_LAST = {}              # tg_id -> ts последнего скана новых потоков
AUTH_FAIL = {}             # tg_id -> (until_ts, notified) — кулдаун при неверных кредах


# ============================================================
# УТИЛИТЫ
# ============================================================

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


def norm(s):
    if s is None:
        return ""
    return re.sub(r"\s+", " ", str(s).replace(" ", " ")).strip().lower()
