"""
СЕРВИСЫ (бизнес-логика): слежка за новыми потоками/парами, обработка целей,
конфликты расписания, планировщик, проверка Telegram initData, троттлинг.
"""

import hashlib
import hmac
import json
import threading
import time
import urllib.parse

import config
from config import (NEWSTREAM_SCAN, NNS_LAST, NOTIFIED, NOTIFIED_CONF, REMIND_MIN,
                    SCHED_TTL, SLOT_SIG, STATE, STREAM_SEEN, TELEGRAM_BOT_TOKEN,
                    TZ_OFFSET, _pool, log, norm, stkey)
from db import load_targets, set_target_field, setting_get, setting_set
from narxoz import (all_subjects, cached, fetch_all_streams, fetch_streams, open_periods,
                    pick_stream, schedule_slots, stream_details, stream_seats,
                    teacher_name)
from notify import notify_user


# ============================================================
# MONITOR / слежка за потоками
# ============================================================

# ============================================================
# ФУНКЦИИ (детально): что боту разрешено делать — глобально и по каждому юзеру.
# Итог = глобальный флаг И персональный. По умолчанию всё включено.
# ============================================================

FEATURES = {
    "active":     "Опрос Narxoz",       # выкл -> юзер полностью пропускается в цикле
    "watch":      "Слежка за целями",   # выкл -> цели не проверяются
    "newstreams": "Новые потоки",       # выкл -> нет скана новых потоков/пар
    "reminders":  "Напоминания о парах",
}

_feat_cache = {}          # key -> (exp_ts, dict) — чтобы не бить в sqlite на каждой проверке
_feat_lock = threading.Lock()


def _feat_key(tg_id):
    return f"feat:{tg_id}" if tg_id else "feat:global"


def feats_get(tg_id=None):
    key = _feat_key(tg_id)
    now = time.time()
    with _feat_lock:
        hit = _feat_cache.get(key)
        if hit and hit[0] > now:
            return dict(hit[1])
    try:
        d = json.loads(setting_get(key, "") or "{}")
    except ValueError:
        d = {}
    out = {k: bool(d.get(k, True)) for k in FEATURES}
    with _feat_lock:
        _feat_cache[key] = (now + 5, dict(out))
    return out


def feats_set(tg_id, patch):
    cur = feats_get(tg_id)
    cur.update({k: bool(v) for k, v in patch.items() if k in FEATURES})
    setting_set(_feat_key(tg_id), json.dumps(cur))
    with _feat_lock:
        _feat_cache.pop(_feat_key(tg_id), None)
    return cur


def feat_on(tg_id, name):
    return feats_get().get(name, True) and feats_get(tg_id).get(name, True)


# ============================================================
# RBAC: РАЗРЕШЕНИЯ И РОЛИ
# ============================================================

def get_user_role(tg_id):
    if config.OWNER_ID and str(tg_id) == str(config.OWNER_ID):
        return "owner"
    from db import user_get
    rec = user_get(tg_id)
    if not rec:
        return "restricted"
    return rec.get("role") or "student"


def get_user_permissions(tg_id):
    role = get_user_role(tg_id)
    defaults = dict(config.ROLE_DEFAULTS.get(role, config.ROLE_DEFAULTS["student"]))
    from db import user_get
    rec = user_get(tg_id)
    if rec and rec.get("permissions"):
        try:
            custom = json.loads(rec["permissions"]) if isinstance(rec["permissions"], str) else rec["permissions"]
            if isinstance(custom, dict):
                defaults.update(custom)
        except Exception:
            pass
    return defaults


def has_permission(tg_id, perm_name):
    # Глобальные тумблеры имеют наивысший приоритет отключения
    g_feats = feats_get()
    if perm_name == "can_watch" and not g_feats.get("watch", True):
        return False

    perms = get_user_permissions(tg_id)
    return bool(perms.get(perm_name, False))


def nns_enabled(tg_id):
    return setting_get(f"newstreams:{tg_id}", "1") != "0"


def nns_set(tg_id, on):
    setting_set(f"newstreams:{tg_id}", "1" if on else "0")


DAY_SHORT = {"MONDAY": "Пн", "TUESDAY": "Вт", "WEDNESDAY": "Ср", "THURSDAY": "Чт",
             "FRIDAY": "Пт", "SATURDAY": "Сб", "SUNDAY": "Вс"}


def overview(auth, periods=None):
    """Что открыто прямо сейчас и где есть места — всё берётся из Narxoz, без настроек."""
    subjects = []
    for s, streams in fetch_all_streams(auth, all_subjects(auth)):
        busy = user_busy(auth, s["subject_id"])
        free = []
        for x in streams:
            students, capacity, left = stream_seats(x)
            if left <= 0 or x.get("id") == s.get("current_stream_id"):
                continue
            slots = schedule_slots(x)
            free.append({"code": x.get("code"), "teacher": teacher_name(x), "free": left,
                         "students": students, "capacity": capacity,
                         "time": ", ".join(f"{DAY_SHORT.get(d.upper(), d)} {t}" for d, t, _r, _b in slots),
                         "conflict": conflict_names(_slot_minutes(slots), busy)})
        free.sort(key=lambda f: (bool(f["conflict"]), -f["free"]))
        subjects.append({"name": s["name"], "total": len(streams), "free": free})
    return {"periods": open_periods(auth) if periods is None else periods, "subjects": subjects}


def overview_text(auth, periods=None):
    data = overview(auth, periods)
    lines = ["Открыто сейчас: " + (", ".join(data["periods"]) or "ничего")]
    for s in data["subjects"]:
        lines.append(f"\n📘 {s['name']} — со свободными местами {len(s['free'])} из {s['total']}")
        for f in s["free"]:
            lines.append(f"• {f['code'] or '—'}: своб.{f['free']} ({f['students']}/{f['capacity']})"
                         f" · {f['teacher'] or 'преподаватель не указан'}"
                         + (f" · {f['time']}" if f["time"] else "")
                         + (" · ⚠️ пересечение" if f["conflict"] else ""))
    text = "\n".join(lines)
    return text if len(text) <= 4000 else text[:3950] + "\n… остальное в /app"


FREE_SEATS = {}   # (tg_id, stream_id) -> свободных мест на прошлом скане


def notify_periods(auth, tg_id):
    """Сообщает об открытии/закрытии регистрации. Состояние в БД — рестарт не спамит."""
    try:
        now_open = open_periods(auth)
    except Exception as e:
        log.warning("[user %s] периоды регистрации: %s", tg_id, str(e)[:120])
        return
    key = f"periods:{tg_id}"
    was = json.loads(setting_get(key, "") or "[]")
    if now_open == was:
        return
    setting_set(key, json.dumps(now_open, ensure_ascii=False))
    opened = sorted(set(now_open) - set(was))
    if opened:
        try:
            summary = "\n\n" + overview_text(auth, now_open)
        except Exception as e:                 # сводка не должна съесть само уведомление
            log.warning("[user %s] сводка: %s", tg_id, str(e)[:120])
            summary = ""
        notify_user(tg_id, f"📢 Открылся период: {', '.join(opened)}. Сайт: du.narxoz.kz{summary}"[:4090])
    for name in set(was) - set(now_open):
        notify_user(tg_id, f"🔒 Закрылся период: {name}.")


def scan_new_streams(auth, tg_id):
    """Раз в NEWSTREAM_SCAN сек уведомляет о: периодах регистрации, новых потоках,
    освободившихся местах и добавленных парах. Первый скан потоков только запоминает базу."""
    if not (nns_enabled(tg_id) and feat_on(tg_id, "newstreams") and has_permission(tg_id, "can_watch")):
        return
    now = time.time()
    if now - NNS_LAST.get(tg_id, 0) < NEWSTREAM_SCAN:
        return
    NNS_LAST[tg_id] = now
    notify_periods(auth, tg_id)
    # по потокам из слежек о месте напишет process_target — не дублируем
    watched, any_subject = set(), set()
    for t in load_targets(tg_id) if feat_on(tg_id, "watch") else []:
        if t.get("enabled"):
            watched.add(t.get("stream_id"))
            watched.update(c.get("stream_id") for c in t.get("chain") or [])
            if t.get("fallback_any"):
                any_subject.add(t.get("subject_id"))
    for s, streams in fetch_all_streams(auth, all_subjects(auth)):
        skey = (tg_id, s["subject_id"])
        seen = STREAM_SEEN.get(skey)          # None -> первый скан этого предмета
        for x in streams:
            sid = x.get("id")
            sig = len(schedule_slots(x))
            prev_sig = SLOT_SIG.get((tg_id, sid))
            SLOT_SIG[(tg_id, sid)] = sig
            students, capacity, free = stream_seats(x)
            prev_free = FREE_SEATS.get((tg_id, sid))
            FREE_SEATS[(tg_id, sid)] = free
            if seen is None:
                continue                       # первый скан — только запоминаем
            if sid not in seen:
                notify_user(tg_id, f"🆕 Новый поток по «{s['name']}»:\n{stream_details(x)}"
                                   "\nЗаписаться: du.narxoz.kz")
                continue
            if (prev_free is not None and prev_free <= 0 < free and sid not in watched
                    and sid != s.get("current_stream_id") and s["subject_id"] not in any_subject):
                notify_user(tg_id, f"🟢 Освободилось место по «{s['name']}» "
                                   f"({students}/{capacity}, своб.{free}):\n{stream_details(x)}"
                                   "\nЗаписаться: du.narxoz.kz")
            if prev_sig is not None and sig > prev_sig:
                notify_user(tg_id, f"➕ В потоке «{x.get('code') or '—'}» по «{s['name']}» "
                                   f"добавились пары ({prev_sig}→{sig}):\n{stream_details(x)}")
        STREAM_SEEN[skey] = {x.get("id") for x in streams}


def prefetch_targets(auth, targets):
    """Параллельно тянем СВЕЖИЕ потоки по всем предметам целей за один раунд I/O
    (уник по subject_id) — чтобы process_target ниже читал уже прогретый кэш,
    а не делал N последовательных запросов. Ключ к скорости захвата мест."""
    uniq = list({t["subject_id"]: t for t in targets if t.get("subject_id")}.values())
    if uniq:
        list(_pool.map(lambda t: fetch_streams(auth, t, fresh=True), uniq))


def chain_candidates(streams, t):
    """Потоки цели в порядке приоритета: основной -> альтернативы -> (опц.) все прочие.
    Старые цели без chain работают как раньше — список из одного потока."""
    by_id = {x.get("id"): x for x in streams}
    out, seen = [], set()
    for sid in [t.get("stream_id")] + [c.get("stream_id") for c in (t.get("chain") or [])]:
        x = by_id.get(sid)
        if x and sid not in seen:
            seen.add(sid)
            out.append(x)
    if not out:
        x = pick_stream(streams, t)          # цели без id — подбор по коду/fuzzy
        if x:
            seen.add(x.get("id"))
            out.append(x)
    if t.get("fallback_any"):                # «иначе любой» — сперва где больше мест
        out += sorted((x for x in streams if x.get("id") not in seen),
                      key=lambda x: -stream_seats(x)[2])
    return out


def process_target(auth, tg_id, t):
    """Только уведомляет: в du.narxoz.kz бот ничего не меняет."""
    tid = t.get("id")
    k = stkey(tg_id, tid)
    streams = fetch_streams(auth, t)   # из прогретого prefetch_targets кэша (свежий на этот цикл)

    # цель на ПРЕДМЕТ: уведомить, как только появится ЛЮБОЙ поток
    if t.get("kind") == "subject":
        if streams:
            STATE["target_status"][k] = f"потоки появились: {len(streams)}"
            notify_user(tg_id, f"🔔 У предмета «{t.get('name')}» появились потоки "
                               f"({len(streams)})! Записаться: du.narxoz.kz")
            set_target_field(tg_id, tid, enabled=False)
        else:
            STATE["target_status"][k] = "потоков ещё нет"
        return

    cands = chain_candidates(streams, t)
    if not cands:
        STATE["target_status"][k] = "поток не открыт"
        NOTIFIED.discard(k)
        NOTIFIED_CONF.discard(k)
        return

    # Записываются вручную на сайте — поэтому текущий поток берём из Narxoz, а не из цели
    current = next((x.get("current_stream_id") for x in all_subjects(auth)
                    if x["subject_id"] == t.get("subject_id")), t.get("current_stream_id"))
    cur_idx = next((i for i, x in enumerate(cands) if x.get("id") == current), None)
    if cur_idx == 0:
        # Уже на самом приоритетном потоке (#1) -> цель полностью выполнена
        students, capacity, _f = stream_seats(cands[0])
        STATE["target_status"][k] = f"записан ✓ ({students}/{capacity})"
        if t.get("enabled"):
            set_target_field(tg_id, tid, enabled=False)
            notify_user(tg_id, f"✅ Уже записан на {cands[0].get('code') or t.get('name')}.")
        return

    # Если уже на одном из альтернативных потоков (cur_idx > 0), ищем только варианты с более высоким приоритетом
    eligible = cands[:cur_idx] if cur_idx is not None else cands

    busy = user_busy(auth, t.get("subject_id"))
    picked, blocked, seats = None, None, []
    for x in eligible:
        students, capacity, free = stream_seats(x)
        seats.append(f"{x.get('code') or '?'}:{free}")
        if free <= 0:
            continue
        conf = conflict_names(_slot_minutes(schedule_slots(x)), busy)
        if conf:
            blocked = blocked or (x, conf, free)
            continue
        picked = (x, students, capacity, free)
        break

    if picked is None:
        cur_note = f" (текущий: {cands[cur_idx].get('code')})" if cur_idx is not None else ""
        STATE["target_status"][k] = ("места есть, но конфликт: " + ", ".join(blocked[1])
                                     if blocked else "мест нет · " + " ".join(seats[:4]) + cur_note)
        NOTIFIED.discard(k)
        if blocked:
            if k not in NOTIFIED_CONF:
                NOTIFIED_CONF.add(k)
                x, conf, free = blocked
                notify_user(tg_id, f"🔔 Есть место: {x.get('code') or t.get('name')} "
                                   f"(своб.{free}), но КОНФЛИКТ по времени с: "
                                   f"{', '.join(conf)}.")
        else:
            NOTIFIED_CONF.discard(k)
        return

    s, students, capacity, free = picked
    NOTIFIED_CONF.discard(k)
    label = s.get("code") or t.get("stream_code") or t.get("name")
    pos = next(i for i, x in enumerate(cands) if x["id"] == s["id"])
    STATE["target_status"][k] = f"{students}/{capacity} своб.{free}"
    alt = f" (вариант {pos + 1} из {len(cands)})" if len(cands) > 1 else ""

    if k not in NOTIFIED:
        NOTIFIED.add(k)
        notify_user(tg_id, f"🔔 Появилось место: {label}{alt} ({students}/{capacity}, своб.{free}).\n"
                           f"{stream_details(s)}\nЗаписаться: du.narxoz.kz")


# ============================================================
# MINI APP API (данные для фронта)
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
    if not init_data:
        return None
    if isinstance(init_data, bytes):
        init_data = init_data.decode("utf-8", errors="ignore")
    init_data = init_data.strip()
    if not init_data:
        return None
    if not TELEGRAM_BOT_TOKEN:
        try:
            pairs = {k: v[0] for k, v in
                     urllib.parse.parse_qs(init_data, keep_blank_values=True).items()}
            return json.loads(pairs.get("user", "{}"))
        except Exception:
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
        auth_ts = int(pairs.get("auth_date", "0"))
        if auth_ts > 0 and (time.time() - auth_ts > 86400 * 7):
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
        slots = schedule_slots(s)
        conf = conflict_names(_slot_minutes(slots), busy)
        out.append({"id": s.get("id"), "code": s.get("code"), "teacher": teacher_name(s),
                    "slots": [{"day": day, "time": tt, "room": room, "building": _b} for (day, tt, room, _b) in slots],
                    "students": students, "capacity": capacity, "free": free,
                    "conflict": bool(conf), "conflict_with": conf})
    return out


def _api_my_raw(auth):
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


def api_my(auth):
    return cached(f"{auth.uid}:api_my", lambda: _api_my_raw(auth))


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


def _cand_pref(c, profile, when, want_teacher="", avoid=frozenset()):
    """Меньше = лучше. Порядок кандидатов, чтобы первое решение уже было хорошим.
    Предпочтения (препод / нежелательные дни) идут первым ключом — иначе их
    вымоет отсечкой MAXC ещё до перебора."""
    days = set(d for (d, _s, _e) in c["m"])
    first = min((s for (_d, s, _e) in c["m"]), default=0)
    pref = (0 if (want_teacher and want_teacher in norm(c["teacher"])) else 1,
            len(days & avoid))
    if profile == "work":
        if days and days <= WEEKEND:
            return pref + (0, first)
        wd = [(s, e) for (d, s, e) in c["m"] if d in WEEKDAYS]
        good = (all(s >= 16 * 60 for (s, _e) in wd) if when == "evening"
                else all(e <= 13 * 60 for (_s, e) in wd))
        return pref + (1 if good else 2, len(days))
    return pref + (len(days), first)   # study: меньше дней, затем раньше


def _gaps(days):
    """Суммарные «окна» внутри дней (для компактности)."""
    total = 0
    for iv in days.values():
        iv = sorted(iv)
        total += (iv[-1][1] - iv[0][0]) - sum(e - s for (s, e) in iv)
    return total


def api_plan(auth, profile, when="morning", teacher="", avoid_days=""):
    """Подбор расписания по ВСЕМ потокам (не только свободным).
    study — минимум учебных дней (максимум выходных) + компактно;
    work — максимум суббота/воскресенье, будни только утром/вечером (по выбору).
    Возвращает предложение с параметрами предмета (можно записаться/следить)."""
    MAXC = 8
    want_teacher = norm(teacher)
    avoid = {d.strip().upper() for d in (avoid_days or "").split(",") if d.strip()}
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
            cands.sort(key=lambda c: _cand_pref(c, profile, when, want_teacher, avoid))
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
        sc -= 4000 * len(used & avoid)                 # нежелательные дни
        if want_teacher:                               # желаемый препод
            sc += 800 * sum(1 for c in placed if want_teacher in norm(c["teacher"]))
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
            item = {"subject": cand["subject"], "name": cand["subject"], "subject_name": cand["subject"],
                    "code": cand["code"], "teacher": cand["teacher"], "stream_id": cand["stream_id"],
                    "current": cand["current"], "free": cand["free"], "slots": fmt(cand["m"])}
            item.update(cand["sp"])
            assignment.append(item)
        elif i < len(order) and order[i]:
            assignment.append({"unplaced": True, "subject": order[i][0]["subject"], "name": order[i][0]["subject"]})
    _sc, unplaced, days = best.get("meta", (0, 0, []))
    valid_streams = [x for x in assignment if not x.get("unplaced")]
    options = []
    if valid_streams:
        options.append({
            "streams": valid_streams,
            "unplaced": [x for x in assignment if x.get("unplaced")],
            "days": days,
            "free_days": max(0, 6 - len([d for d in days if d != "SUNDAY"])),
            "windows": 0,
            "score": round(max(50, 100 + (_sc / 100)))
        })
    return {"profile": profile, "when": when, "teacher": teacher,
            "avoid_days": sorted(avoid), "assignment": assignment, "options": options,
            "days": days, "days_off": max(0, 6 - len([d for d in days if d != "SUNDAY"])),
            "unplaced": unplaced, "capped": stopped[0]}


# ============================================================
# #5 НАПОМИНАНИЯ О ПАРАХ
# ============================================================

DOW_IDX = ["MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY"]
_reminded = set()          # (tg_id, дата, stream_id, время) — чтобы не слать дважды


def remind_enabled(tg_id):
    return setting_get(f"remind:{tg_id}", "1") != "0"


def remind_set(tg_id, on):
    setting_set(f"remind:{tg_id}", "1" if on else "0")


def my_schedule(auth):
    """Расписание из отдельного длинного кэша: напоминания не должны
    добавлять нагрузку на Narxoz (пары меняются раз в семестр, не раз в минуту)."""
    return cached(f"{auth.uid}:sched", lambda: api_my(auth), ttl=SCHED_TTL)


def local_now():
    """Локальное время вуза = UTC + TZ_OFFSET (сервер может жить в UTC)."""
    return time.gmtime(time.time() + TZ_OFFSET * 3600)


def _in_semester(now):
    """Уважаем академический календарь: вне семестра не напоминаем."""
    today = time.strftime("%Y-%m-%d", now)
    start, end = setting_get("acad_start", ""), setting_get("acad_end", "")
    return (not start or today >= start) and (not end or today <= end)


def due_reminders(items, now, window=1):
    """Пары, которые начнутся через REMIND_MIN минут (окно window мин)."""
    day = DOW_IDX[now.tm_wday]
    cur = now.tm_hour * 60 + now.tm_min
    out = []
    for it in items:
        for sl in it.get("slots") or []:
            if (sl.get("day") or "").upper() != day:
                continue
            start = (_slot_minutes([(sl.get("day"), sl.get("time"), "", "")]) or [(0, 0, 0)])[0][1]
            left = start - cur
            if REMIND_MIN <= left < REMIND_MIN + window:
                out.append((it, sl, left))
    return out


def send_reminders(tg_id, auth):
    now = local_now()
    if not _in_semester(now):
        return 0
    sent = 0
    for it, sl, left in due_reminders(my_schedule(auth), now):
        key = (tg_id, time.strftime("%Y-%m-%d", now), it.get("stream_id"), sl.get("time"))
        if key in _reminded:
            continue
        _reminded.add(key)
        where = " · ".join(p for p in (sl.get("building"), sl.get("room")) if p)
        line = f"⏰ Через {left} мин: {it['name']}"
        line += "\n" + str(sl.get("time") or "")
        if where:
            line += " · " + where
        if it.get("teacher"):
            line += "\n👤 " + it["teacher"]
        notify_user(tg_id, line, dedup=False)
        sent += 1
    if len(_reminded) > 5000:
        _reminded.clear()
    return sent


def reminders_tick(uids, auth_for):
    """Один проход: вызывается раз в минуту из auto_bot."""
    for uid in uids:
        if not (remind_enabled(uid) and feat_on(uid, "reminders")):
            continue
        try:
            auth = auth_for(uid)
            if auth:
                send_reminders(uid, auth)
        except Exception as e:
            log.warning("reminders[%s]: %s", uid, e)
