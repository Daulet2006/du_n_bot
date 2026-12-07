"""
NARXOZ API: низкоуровневый HTTP, класс Auth (логин + авто-рефреш токена),
пер-юзерный кэш авторизаций, TTL-кэш и хелперы по потокам/предметам/расписанию.
"""

import base64
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import config
from config import BASE_URL, CACHE_TTL, HTTP_TIMEOUT, _pool, dec, log, norm
from db import user_get


# ============================================================
# HTTP low-level (stdlib)
# ============================================================

class ApiError(Exception):
    def __init__(self, status, body):
        super().__init__(f"HTTP {status}: {' '.join(str(body).split())[:200]}")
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
    if status in (502, 503, 504):      # шлюз Narxoz моргнул — один тихий ретрай
        time.sleep(1.5)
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


_user_auths = {}
_user_auths_lock = threading.Lock()


def get_auth_for(tg_id):
    """Auth для одобренного юзера (или владельца). None — если нет доступа."""
    if config.OWNER_ID and str(tg_id) == str(config.OWNER_ID):
        return config.AUTH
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

_cache = {}
_cache_lock = threading.Lock()


def cached(key, producer, ttl=None):
    if ttl is None:
        ttl = 86400 if config.REG_CLOSED else CACHE_TTL
    now = time.time()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and hit[0] > now:
            return hit[1]
    value = producer()
    with _cache_lock:
        _cache[key] = (now + ttl, value)
        if len(_cache) > 512:
            for k in [k for k, (exp, _v) in _cache.items() if exp <= now]:
                _cache.pop(k, None)
    return value


def cache_clear(prefix=""):
    with _cache_lock:
        for k in [k for k in _cache if k.startswith(prefix)]:
            _cache.pop(k, None)


# ============================================================
# NARXOZ helpers (потоки / предметы / расписание)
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
    if not isinstance(stream, dict):
        return 0, 0, 0

    cap = 0
    for k in ("capacity", "maxCapacity", "limit", "maxStudents"):
        val = stream.get(k)
        if val is not None:
            try:
                cap = int(val)
                break
            except (ValueError, TypeError):
                pass

    students = None
    for k in ("academicStreamStudents", "students", "studentList"):
        val = stream.get(k)
        if isinstance(val, list):
            students = len(val)
            break
        elif isinstance(val, (int, float)):
            students = int(val)
            break
        elif isinstance(val, dict):
            students = len(val)
            break

    if students is None:
        for k in ("studentCount", "studentsCount", "registeredCount",
                  "registeredStudentsCount", "enrolledCount", "enrolled",
                  "busy", "busyPlaces", "occupied", "count"):
            val = stream.get(k)
            if val is not None:
                try:
                    students = int(val)
                    break
                except (ValueError, TypeError):
                    pass

    free = None
    for k in ("freePlaces", "free", "available", "availablePlaces", "freeCount", "vacant"):
        val = stream.get(k)
        if val is not None:
            try:
                free = int(val)
                break
            except (ValueError, TypeError):
                pass

    if students is not None and free is not None:
        if cap == 0 and (students + free > 0):
            cap = students + free
    elif students is not None:
        free = max(cap - students, 0) if cap else 0
    elif free is not None:
        students = max(cap - free, 0) if cap else 0
    else:
        students = 0
        free = cap

    return max(students, 0), max(cap, 0), max(free, 0)


DOW_RU = {
    "MONDAY": "Пн", "TUESDAY": "Вт", "WEDNESDAY": "Ср", "THURSDAY": "Чт",
    "FRIDAY": "Пт", "SATURDAY": "Сб", "SUNDAY": "Вс",
    "1": "Пн", "2": "Вт", "3": "Ср", "4": "Чт", "5": "Пт", "6": "Сб", "7": "Вс",
}


def stream_details(stream):
    """Человекочитаемый разбор потока: код, препод, места и по-парно день/время/аудитория."""
    head = f"код {stream.get('code') or '—'}"
    tname = teacher_name(stream)
    if tname:
        head += f", препод: {tname}"
    st, cap, free = stream_seats(stream)
    if cap:
        head += f", мест {st}/{cap} (своб. {free})"
    lines = []
    for i, (day, tt, room, bld) in enumerate(schedule_slots(stream), 1):
        d = DOW_RU.get(day, day or "?")
        where = " ".join(p for p in (bld, room) if p)
        lines.append(f"  {i}-я пара: {d} {tt}".rstrip() + (f" · {where}" if where else ""))
    return head + ("\n" + "\n".join(lines) if lines else "")


def streams_url(t):
    return (f"{BASE_URL}/api/individual-curriculums/{t['curriculum_id']}"
            f"/curriculum/academic-streams?"
            + urllib.parse.urlencode({
                "subjectId": t["subject_id"],
                "studyYearsId": t["study_years_id"],
                "period": t.get("period") or 1,
            }))


def _fetch_streams_raw(auth, t):
    if not (t.get("curriculum_id") and t.get("subject_id") and t.get("study_years_id")):
        return []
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
                "credits": subj.get("credit") or row.get("credits") or 0,
            })
        return out

    result = []
    for part in _pool.map(subjects_of, curriculums):
        result.extend(part)
    return result


def all_subjects(auth):
    return cached(f"{auth.uid}:subjects", lambda: _all_subjects_raw(auth))


# eventTypeId периодов регистрации — константы фронтенда du.narxoz.kz
PERIODS = {
    "c4318a2a-7d64-40cb-9b07-d226b1398618": "Пререгистрация",
    "e9de64d5-9cc2-4d52-9c2f-5aaf3b54ab22": "Регистрация",
    "e1983575-cbcd-41d0-a4cf-d3b252ba3617": "Add/Drop",
    "6cc4dfde-35f5-4497-9ed2-8b95eab40255": "Поздняя регистрация",
    "5e9f3a2b-7c4d-4b0f-9a1e-3d2c6b8f0e4a": "Пререгистрация на физкультуру",
    "4d8e2f1a-6b3c-4a9e-8f0d-2c1b5a7e9d3f": "Регистрация на физкультуру",
}


def open_periods(auth):
    """Названия периодов регистрации, открытых сейчас для этого студента."""
    query = urllib.parse.urlencode([("eventTypeIds", i) for i in PERIODS])
    rows = auth.call("GET", f"{BASE_URL}/api/system-calendars/my/items/status/batch?{query}")
    return sorted(PERIODS[r["eventTypeId"]] for r in rows
                  if r.get("opened") and r.get("eventTypeId") in PERIODS)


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
