"""СЛОЙ ДАННЫХ: SQLite + миграции, пользователи, настройки, цели-слежки."""

import json
import sqlite3
import threading
import time

from config import DATA_DIR, DB_PATH, dec, enc, log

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
    # v2 — служба поддержки (тикеты)
    """
    CREATE TABLE IF NOT EXISTS support_tickets(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tg_id INTEGER NOT NULL,
        user_name TEXT,
        user_username TEXT,
        text TEXT NOT NULL,
        reply TEXT,
        status TEXT NOT NULL DEFAULT 'open',
        created_at INTEGER NOT NULL,
        replied_at INTEGER
    );
    CREATE INDEX IF NOT EXISTS idx_tickets_tg ON support_tickets(tg_id);
    CREATE INDEX IF NOT EXISTS idx_tickets_status ON support_tickets(status);
    """,
    # v3 — роли, пермишены, журнал аудита и уведомлений, Add/Drop каталог
    """
    CREATE TABLE IF NOT EXISTS audit_logs(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tg_id INTEGER,
        user_name TEXT,
        action TEXT NOT NULL,
        details TEXT,
        status TEXT NOT NULL,
        message TEXT,
        created_at INTEGER NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_audit_tg ON audit_logs(tg_id);
    CREATE INDEX IF NOT EXISTS idx_audit_action ON audit_logs(action);
    CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_logs(created_at);

    CREATE TABLE IF NOT EXISTS notification_logs(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tg_id INTEGER NOT NULL,
        type TEXT NOT NULL,
        title TEXT,
        message TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'sent',
        created_at INTEGER NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_notif_tg ON notification_logs(tg_id);
    CREATE INDEX IF NOT EXISTS idx_notif_created ON notification_logs(created_at);

    CREATE TABLE IF NOT EXISTS add_drop_catalog(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        curriculum_id TEXT NOT NULL,
        subject_id TEXT NOT NULL,
        name TEXT NOT NULL,
        credits INTEGER DEFAULT 0,
        department TEXT DEFAULT '',
        data TEXT DEFAULT '{}',
        updated_at INTEGER NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_ad_cur ON add_drop_catalog(curriculum_id);
    """
]


def _db():
    conn = sqlite3.connect(str(DB_PATH), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _ensure_user_columns(conn):
    """Проверяет наличие колонок role и permissions в таблице users."""
    try:
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(users)").fetchall()]
        if "role" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN role TEXT DEFAULT 'student'")
        if "permissions" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN permissions TEXT DEFAULT '{}'")
        conn.commit()
    except Exception as e:
        log.warning("ensure_user_columns: %s", e)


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
            _ensure_user_columns(conn)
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
            if not row:
                return None
            d = dict(row)
            d.setdefault("role", "student")
            d.setdefault("permissions", "{}")
            return d
        finally:
            conn.close()


def user_upsert_request(tg_id, username, name, narxoz_username, pwd_enc):
    with _db_lock:
        conn = _db()
        try:
            _ensure_user_columns(conn)
            ex = conn.execute("SELECT tg_id, role, permissions FROM users WHERE tg_id=?", (int(tg_id),)).fetchone()
            if ex:
                conn.execute("UPDATE users SET username=?,name=?,narxoz_username=?,"
                             "narxoz_password_enc=? WHERE tg_id=?",
                             (username, name, narxoz_username, pwd_enc, int(tg_id)))
            else:
                conn.execute("INSERT INTO users(tg_id,username,name,narxoz_username,"
                             "narxoz_password_enc,status,role,permissions,created_at) "
                             "VALUES(?,?,?,?,?,'pending','student','{}',?)",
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


def user_set_role(tg_id, role):
    with _db_lock:
        conn = _db()
        try:
            _ensure_user_columns(conn)
            conn.execute("UPDATE users SET role=? WHERE tg_id=?", (str(role).strip().lower(), int(tg_id)))
            conn.commit()
        finally:
            conn.close()


def user_set_permissions(tg_id, permissions):
    perms_str = json.dumps(permissions) if isinstance(permissions, dict) else str(permissions)
    with _db_lock:
        conn = _db()
        try:
            _ensure_user_columns(conn)
            conn.execute("UPDATE users SET permissions=? WHERE tg_id=?", (perms_str, int(tg_id)))
            conn.commit()
        finally:
            conn.close()


def user_delete(tg_id):
    with _db_lock:
        conn = _db()
        try:
            conn.execute("DELETE FROM users WHERE tg_id=?", (int(tg_id),))
            conn.execute("DELETE FROM targets WHERE tg_id=?", (int(tg_id),))
            conn.execute("DELETE FROM support_tickets WHERE tg_id=?", (int(tg_id),))
            conn.execute("DELETE FROM audit_logs WHERE tg_id=?", (int(tg_id),))
            conn.execute("DELETE FROM notification_logs WHERE tg_id=?", (int(tg_id),))
            conn.commit()
        finally:
            conn.close()


def users_list():
    with _db_lock:
        conn = _db()
        try:
            _ensure_user_columns(conn)
            return [dict(r) for r in
                    conn.execute("SELECT tg_id,username,name,narxoz_username,status,role,permissions,created_at,approved_at "
                                 "FROM users ORDER BY created_at DESC").fetchall()]
        finally:
            conn.close()


def paginated_users(limit=20, offset=0, status=None, role=None, search=None):
    with _db_lock:
        conn = _db()
        try:
            _ensure_user_columns(conn)
            conds = []
            params = []
            if status:
                conds.append("status=?")
                params.append(status)
            if role:
                conds.append("role=?")
                params.append(role)
            if search:
                s = f"%{search.strip().lower()}%"
                conds.append("(LOWER(name) LIKE ? OR LOWER(username) LIKE ? OR LOWER(narxoz_username) LIKE ? OR CAST(tg_id AS TEXT) LIKE ?)")
                params.extend([s, s, s, s])
            
            where = f"WHERE {' AND '.join(conds)}" if conds else ""
            
            count_row = conn.execute(f"SELECT COUNT(*) c FROM users {where}", params).fetchone()
            total = count_row["c"] if count_row else 0
            
            query = f"SELECT tg_id,username,name,narxoz_username,status,role,permissions,created_at,approved_at FROM users {where} ORDER BY created_at DESC LIMIT ? OFFSET ?"
            rows = conn.execute(query, params + [int(limit), int(offset)]).fetchall()
            return [dict(r) for r in rows], total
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


def paginated_targets(tg_id, limit=10, offset=0, filter_mode=None):
    all_t = load_targets(tg_id)
    if filter_mode == "active":
        all_t = [t for t in all_t if t.get("enabled")]
    elif filter_mode == "paused":
        all_t = [t for t in all_t if not t.get("enabled")]
    elif filter_mode == "autoreg":
        all_t = [t for t in all_t if t.get("auto_register")]
    elif filter_mode == "notify":
        all_t = [t for t in all_t if not t.get("auto_register")]
    
    total = len(all_t)
    return all_t[offset:offset + limit], total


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
# БЭКАП: онлайн-копия sqlite (без остановки бота) + ротация
# ============================================================

BACKUP_DIR = DATA_DIR / "backups"
BACKUP_KEEP = 7


def backup(keep=BACKUP_KEEP):
    """Консистентная копия БД через sqlite3.backup(). Возвращает путь или None."""
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("bot-%Y%m%d-%H%M%S")
    dst = BACKUP_DIR / f"{stamp}.db"
    n = 1
    while dst.exists():
        n += 1
        dst = BACKUP_DIR / f"{stamp}-{n}.db"
    with _db_lock:
        src = _db()
        try:
            out = sqlite3.connect(str(dst))
            try:
                src.backup(out)
            finally:
                out.close()
        finally:
            src.close()
    old = sorted(BACKUP_DIR.glob("bot-*.db"))[:-keep]
    for f in old:
        try:
            f.unlink()
        except OSError:
            pass
    log.info("Бэкап БД: %s (%.1f КБ), храним %d", dst.name, dst.stat().st_size / 1024, keep)
    return dst


# ============================================================
# Секреты внешних сервисов на юзера
# ============================================================

def cred_get(tg_id, service):
    return dec(setting_get(f"cred:{tg_id}:{service}", "") or "")


def cred_set(tg_id, service, value):
    setting_set(f"cred:{tg_id}:{service}", enc(value) if value else "")


# ============================================================
# СЛУЖБА ПОДДЕРЖКИ (SUPPORT TICKETS)
# ============================================================

def ticket_create(tg_id, text, user_name=None, user_username=None):
    with _db_lock:
        conn = _db()
        try:
            cur = conn.execute(
                "INSERT INTO support_tickets(tg_id, user_name, user_username, text, status, created_at) "
                "VALUES(?,?,?,?,?,?)",
                (int(tg_id), user_name or "", (user_username or "").lstrip("@"), text.strip(),
                 "open", int(time.time()))
            )
            conn.commit()
            return cur.lastrowid
        finally:
            conn.close()


def ticket_get(ticket_id):
    with _db_lock:
        conn = _db()
        try:
            row = conn.execute("SELECT * FROM support_tickets WHERE id=?", (int(ticket_id),)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()


def ticket_count(tg_id):
    with _db_lock:
        conn = _db()
        try:
            row = conn.execute("SELECT COUNT(*) c FROM support_tickets WHERE tg_id=?",
                               (int(tg_id),)).fetchone()
            return row["c"] if row else 0
        finally:
            conn.close()


def tickets_user(tg_id, limit=50, offset=0):
    with _db_lock:
        conn = _db()
        try:
            rows = conn.execute(
                "SELECT * FROM support_tickets WHERE tg_id=? ORDER BY id DESC LIMIT ? OFFSET ?",
                (int(tg_id), limit, offset)
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


def tickets_all(status=None, limit=50, offset=0):
    with _db_lock:
        conn = _db()
        try:
            if status:
                rows = conn.execute(
                    "SELECT * FROM support_tickets WHERE status=? ORDER BY id DESC LIMIT ? OFFSET ?",
                    (status, limit, offset)
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM support_tickets ORDER BY id DESC LIMIT ? OFFSET ?",
                    (limit, offset)
                ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


def paginated_tickets(limit=20, offset=0, status=None, tg_id=None):
    with _db_lock:
        conn = _db()
        try:
            conds = []
            params = []
            if status:
                conds.append("status=?")
                params.append(status)
            if tg_id:
                conds.append("tg_id=?")
                params.append(int(tg_id))
            where = f"WHERE {' AND '.join(conds)}" if conds else ""
            c_row = conn.execute(f"SELECT COUNT(*) c FROM support_tickets {where}", params).fetchone()
            total = c_row["c"] if c_row else 0
            rows = conn.execute(f"SELECT * FROM support_tickets {where} ORDER BY id DESC LIMIT ? OFFSET ?",
                                params + [int(limit), int(offset)]).fetchall()
            return [dict(r) for r in rows], total
        finally:
            conn.close()


def ticket_reply(ticket_id, reply_text):
    with _db_lock:
        conn = _db()
        try:
            conn.execute(
                "UPDATE support_tickets SET reply=?, status='replied', replied_at=? WHERE id=?",
                (reply_text.strip(), int(time.time()), int(ticket_id))
            )
            conn.commit()
            row = conn.execute("SELECT * FROM support_tickets WHERE id=?", (int(ticket_id),)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()


def ticket_close(ticket_id):
    with _db_lock:
        conn = _db()
        try:
            conn.execute("UPDATE support_tickets SET status='closed' WHERE id=?", (int(ticket_id),))
            conn.commit()
            row = conn.execute("SELECT * FROM support_tickets WHERE id=?", (int(ticket_id),)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()


def ticket_open_count():
    with _db_lock:
        conn = _db()
        try:
            row = conn.execute("SELECT COUNT(*) c FROM support_tickets WHERE status='open'").fetchone()
            return row["c"] if row else 0
        finally:
            conn.close()


# ============================================================
# АУДИТ ОПЕРАЦИЙ (AUDIT LOGS) — Регистрации, Свопы, Откаты (Rollbacks)
# ============================================================

def audit_log_add(tg_id, action, details="", status="success", message="", user_name=""):
    with _db_lock:
        conn = _db()
        try:
            cur = conn.execute(
                "INSERT INTO audit_logs(tg_id, user_name, action, details, status, message, created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (int(tg_id) if tg_id else None, user_name or "", str(action), str(details),
                 str(status), str(message), int(time.time()))
            )
            conn.commit()
            return cur.lastrowid
        finally:
            conn.close()


def audit_logs_list(limit=50, offset=0, action=None, tg_id=None):
    with _db_lock:
        conn = _db()
        try:
            conds = []
            params = []
            if action:
                conds.append("action=?")
                params.append(action)
            if tg_id:
                conds.append("tg_id=?")
                params.append(int(tg_id))
            where = f"WHERE {' AND '.join(conds)}" if conds else ""
            c_row = conn.execute(f"SELECT COUNT(*) c FROM audit_logs {where}", params).fetchone()
            total = c_row["c"] if c_row else 0
            rows = conn.execute(f"SELECT * FROM audit_logs {where} ORDER BY id DESC LIMIT ? OFFSET ?",
                                params + [int(limit), int(offset)]).fetchall()
            return [dict(r) for r in rows], total
        finally:
            conn.close()


# ============================================================
# ЖУРНАЛ УВЕДОМЛЕНИЙ (NOTIFICATION LOGS)
# ============================================================

def notification_log_add(tg_id, ntype, title, message, status="sent"):
    with _db_lock:
        conn = _db()
        try:
            cur = conn.execute(
                "INSERT INTO notification_logs(tg_id, type, title, message, status, created_at) "
                "VALUES(?,?,?,?,?,?)",
                (int(tg_id), str(ntype), str(title or ""), str(message), str(status), int(time.time()))
            )
            conn.commit()
            return cur.lastrowid
        finally:
            conn.close()


def notifications_user(tg_id, limit=20, offset=0):
    with _db_lock:
        conn = _db()
        try:
            c_row = conn.execute("SELECT COUNT(*) c FROM notification_logs WHERE tg_id=?", (int(tg_id),)).fetchone()
            total = c_row["c"] if c_row else 0
            rows = conn.execute(
                "SELECT * FROM notification_logs WHERE tg_id=? ORDER BY id DESC LIMIT ? OFFSET ?",
                (int(tg_id), int(limit), int(offset))
            ).fetchall()
            return [dict(r) for r in rows], total
        finally:
            conn.close()


