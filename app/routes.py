"""РОУТЫ: HTTP-обработчик мини-аппа (GET/POST) + запуск сервера."""

import json
import re
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import config
from config import (BASE_DIR, HTTP_PORT, MAX_USERS_DEFAULT, NOTIFIED, NOTIFIED_CONF,
                    STATE, enc, fmt_dur, log, stkey)
from db import (backup, count_approved, delete_target, load_targets, set_target_field,
                setting_get, setting_set, ticket_close, ticket_count, ticket_create,
                ticket_get, ticket_open_count, ticket_reply, tickets_all, tickets_user,
                upsert_target, user_delete, user_get, user_upsert_request, users_list)
from narxoz import (ApiError, Auth, all_subjects, cache_clear, drop_user_auth,
                    fetch_streams, get_auth_for, grab_stream, schedule_slots, unselect)
from notify import (admin_approve, admin_block, admin_preapprove, broadcast,
                    maybe_auto_approve, notify_new_request, notify_new_ticket,
                    notify_ticket_reply, notify_user, preapproved_list,
                    preapproved_remove, tg_send_document)
from metrics import record_request, request_stats, server_metrics
from services import (FEATURES, _slot_minutes, _throttle_hit, api_my, api_plan,
                      api_streams, conflict_names, feats_get, feats_set, nns_enabled,
                      nns_set, remind_enabled, remind_set, user_busy, verify_init_data)

_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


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
        init_data = (self.headers.get("X-Init-Data")
                     or self.headers.get("X-Telegram-Init-Data")
                     or "")
        user = verify_init_data(init_data)
        if not user:
            if not init_data and config.OWNER_ID:
                rec = user_get(config.OWNER_ID)
                name = rec.get("name") if rec else "Admin"
                return {"tg_id": int(config.OWNER_ID), "user": {"id": int(config.OWNER_ID), "first_name": name}, "status": "approved", "admin": True}
            return None
        tg_id = user.get("id")
        self._tg = tg_id
        self._name = user.get("first_name") or user.get("username") or ""
        is_owner = config.OWNER_ID and str(tg_id) == str(config.OWNER_ID)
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
                out = {"status": ctx["status"], "admin": ctx["admin"], "tg_id": ctx["tg_id"],
                       "name": ctx["user"].get("first_name"),
                       "notify_new_streams": nns_enabled(ctx["tg_id"]),
                       "remind": remind_enabled(ctx["tg_id"]),
                       "acad_start": setting_get("acad_start", ""),
                       "acad_end": setting_get("acad_end", ""),
                       "reg_closed": config.REG_CLOSED}
                if ctx["admin"]:
                    out["max_users"] = int(setting_get("max_users", MAX_USERS_DEFAULT))
                    out["approved"] = count_approved()
                return self._send(200, out)
            if u.path == "/api/support/tickets":
                is_app = bool(ctx["admin"] or (ctx["status"] == "approved"))
                cnt = ticket_count(ctx["tg_id"])
                res = {
                    "tickets": tickets_user(ctx["tg_id"]),
                    "attempts": cnt,
                    "max_attempts": None if is_app else 3,
                    "can_send": bool(is_app or cnt < 3),
                    "status": ctx["status"],
                }
                if ctx["admin"]:
                    adm_st = q.get("status", [None])[0]
                    res["all_tickets"] = tickets_all(status=adm_st)
                    res["open_count"] = ticket_open_count()
                return self._send(200, res)
            if u.path == "/api/admin/users":
                if not ctx["admin"]:
                    return self._send(403, {"error": "forbidden"})
                users = [dict(u, features=feats_get(u["tg_id"])) for u in users_list()]
                return self._send(200, {"users": users,
                                        "max_users": int(setting_get("max_users", MAX_USERS_DEFAULT)),
                                        "approved": count_approved(),
                                        "preapproved": preapproved_list(),
                                        "feature_names": FEATURES,
                                        "features_global": feats_get(),
                                        "features_me": feats_get(config.OWNER_ID)})
            if u.path == "/api/admin/metrics":
                if not ctx["admin"]:
                    return self._send(403, {"error": "forbidden"})
                return self._send(200, {"server": server_metrics(), "requests": request_stats(),
                                        "uptime": fmt_dur(time.time() - STATE["start_time"]),
                                        "checks": STATE["checks"]})
            if u.path == "/api/admin/logs":
                if not ctx["admin"]:
                    return self._send(403, {"error": "forbidden"})
                lvl = q.get("level", [""])[0].upper()
                items = list(config.RECENT_LOGS)
                if not items:
                    log_file = config.LOG_DIR / "auto_bot.log"
                    if log_file.exists():
                        try:
                            lines = log_file.read_text(encoding="utf-8", errors="ignore").splitlines()[-300:]
                            for line in lines:
                                parts = line.split(" | ", 2)
                                if len(parts) == 3:
                                    items.append({"time": parts[0].strip(), "level": parts[1].strip(), "msg": parts[2].strip()})
                                else:
                                    items.append({"time": "", "level": "INFO", "msg": line})
                        except Exception:
                            pass
                if lvl:
                    items = [x for x in items if x.get("level") == lvl]
                items.reverse()
                return self._send(200, {"logs": items[:150]})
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
                                                q.get("when", ["morning"])[0],
                                                q.get("teacher", [""])[0][:60],
                                                q.get("avoid_days", [""])[0][:60]))
            if u.path == "/api/targets":
                return self._send(200, {"targets": load_targets(ctx["tg_id"]),
                                        "status": STATE["target_status"],
                                        "prefix": f"{ctx['tg_id']}:"})
        except ApiError as e:
            if e.status in (400, 401, 403, 404):   # креды на сайте изменились/протухли
                drop_user_auth(ctx["tg_id"])
                return self._send(403, {"error": "bad_credentials"})
            log.warning("API GET %s: narxoz %s", u.path, e)
            return self._send(503, {"error": "narxoz_busy"})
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

            if u.path == "/api/support/create":
                text = (body.get("text") or "").strip()
                if not text:
                    return self._send(400, {"error": "need_text"})
                is_app = bool(ctx["admin"] or (ctx["status"] == "approved"))
                cnt = ticket_count(tg_id)
                if not is_app and cnt >= 3:
                    return self._send(429, {"error": "limit_exceeded", "attempts": cnt, "max_attempts": 3})
                name = ctx["user"].get("first_name") or ctx["user"].get("username")
                uname = ctx["user"].get("username")
                tid = ticket_create(tg_id, text, user_name=name, user_username=uname)
                notify_new_ticket(tid, tg_id, name, uname, text, attempts_count=cnt + 1, is_approved=is_app)
                return self._send(200, {
                    "ok": True,
                    "ticket_id": tid,
                    "attempts": cnt + 1,
                    "max_attempts": None if is_app else 3,
                    "can_send": bool(is_app or (cnt + 1 < 3))
                })

            # ---- admin ----
            if u.path.startswith("/api/admin/"):
                if not ctx["admin"]:
                    return self._send(403, {"error": "forbidden"})
                if u.path == "/api/admin/approve":
                    ok, m = admin_approve(body["tg_id"])
                    return self._send(200, {"ok": ok, "message": m})
                if u.path == "/api/admin/approve_all":
                    cnt = 0
                    for u_item in users_list():
                        if u_item.get("status") == "pending":
                            ok, _ = admin_approve(u_item["tg_id"])
                            if ok:
                                cnt += 1
                    return self._send(200, {"ok": True, "approved_count": cnt})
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
                if u.path == "/api/admin/logs/clear":
                    config.RECENT_LOGS.clear()
                    return self._send(200, {"ok": True})
                if u.path == "/api/admin/preapprove":
                    ok, m = admin_preapprove(body.get("username", ""))
                    return self._send(200, {"ok": ok, "message": m})
                if u.path == "/api/admin/preapprove_remove":
                    preapproved_remove((body.get("username", "")).lstrip("@").strip().lower())
                    return self._send(200, {"ok": True})
                if u.path == "/api/admin/support/reply":
                    tid = body.get("ticket_id")
                    reply_text = (body.get("reply") or "").strip()
                    if not tid or not reply_text:
                        return self._send(400, {"error": "need_params"})
                    t_rec = ticket_get(tid)
                    if not t_rec:
                        return self._send(404, {"error": "ticket_not_found"})
                    ticket_reply(tid, reply_text)
                    notify_ticket_reply(tid, t_rec["tg_id"], reply_text)
                    return self._send(200, {"ok": True})
                if u.path == "/api/admin/support/close":
                    tid = body.get("ticket_id")
                    if not tid:
                        return self._send(400, {"error": "need_params"})
                    ticket_close(tid)
                    return self._send(200, {"ok": True})
                if u.path == "/api/admin/backup":
                    path = backup()
                    ok = tg_send_document(config.OWNER_ID, path.name, path.read_bytes(),
                                          caption="🗄 Бэкап БД по запросу")
                    return self._send(200, {"ok": True, "file": path.name, "sent": ok})
                if u.path == "/api/admin/features":
                    # tg_id отсутствует/пусто -> глобальные флаги, иначе персональные
                    target = body.get("tg_id")
                    return self._send(200, {"ok": True,
                        "features": feats_set(int(target) if target else None,
                                              body.get("features") or {})})
                if u.path == "/api/admin/regmode":
                    # режим календаря: бот перестаёт опрашивать Narxoz и запрещает записи
                    config.REG_CLOSED = bool(body.get("closed"))
                    setting_set("reg_closed", "1" if config.REG_CLOSED else "0")
                    cache_clear()          # сбрасываем кэш, чтобы TTL пересчитался
                    return self._send(200, {"ok": True, "closed": config.REG_CLOSED})
                if u.path == "/api/admin/calendar":
                    # начало/конец семестра (ISO YYYY-MM-DD или пусто = очистить)
                    s = (body.get("start") or "").strip()[:10]
                    e = (body.get("end") or "").strip()[:10]
                    if (s and not _ISO_DATE.match(s)) or (e and not _ISO_DATE.match(e)):
                        return self._send(400, {"error": "bad_date"})
                    setting_set("acad_start", s)
                    setting_set("acad_end", e)
                    return self._send(200, {"ok": True})

            # ---- всё остальное: только approved ----
            if ctx["status"] != "approved":
                return self._send(403, {"error": "not_approved", "status": ctx["status"]})
            auth = get_auth_for(tg_id)
            if not auth:
                return self._send(403, {"error": "not_approved", "status": ctx["status"]})

            if config.REG_CLOSED and u.path in ("/api/register", "/api/unselect", "/api/targets"):
                return self._send(403, {"error": "reg_closed"})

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
            if u.path in ("/api/targets", "/api/targets/update"):
                tid = body.get("id") or uuid.uuid4().hex[:8]
                kind = body.get("kind", "stream")
                target = {"id": tid, "kind": kind, "enabled": body.get("enabled", True),
                          "match": "subject" if kind == "subject" else "id",
                          "auto_register": (kind == "stream"
                                            and bool(body.get("auto_register", True)))}
                for key in ("name", "curriculum_id", "icsid", "subject_id", "study_years_id",
                            "period", "current_stream_id", "stream_id", "stream_code",
                            "chain", "fallback_any"):
                    if key in body:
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
                if "remind" in body:
                    remind_set(tg_id, bool(body["remind"]))
                return self._send(200, {"ok": True})
        except ApiError as e:
            if e.status in (400, 401, 403, 404):   # креды на сайте изменились/протухли
                drop_user_auth(tg_id)
                return self._send(403, {"error": "bad_credentials"})
            log.warning("API POST %s: narxoz %s", u.path, e)
            return self._send(503, {"error": "narxoz_busy"})
        except Exception as e:
            log.warning("API POST %s: %s", u.path, e)
            return self._send(500, {"error": str(e)})
        return self._send(404, {"error": "not found"})


def start_http_server():
    srv = ThreadingHTTPServer(("0.0.0.0", HTTP_PORT), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log.info("HTTP-сервер мини-аппа слушает :%d", HTTP_PORT)
