"""РОУТЫ: HTTP-обработчик мини-аппа (GET/POST) + запуск сервера."""

import json
import math
import re
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import config
from config import (ADD_DROP_EVENT_TYPE_ID, BASE_DIR, HTTP_PORT, MAX_USERS_DEFAULT,
                    NOTIFIED, NOTIFIED_CONF, ROLES, ROLE_DEFAULTS, STATE,
                    SYSTEM_CALENDAR_EVENT_TYPE_ID, enc, fmt_dur, log, stkey)
from db import (audit_log_add, audit_logs_list, backup, count_approved, delete_target,
                load_targets, notification_log_add, notifications_user, paginated_targets,
                paginated_tickets, paginated_users, set_target_field, setting_get,
                setting_set, ticket_close, ticket_count, ticket_create, ticket_get,
                ticket_open_count, ticket_reply, tickets_all, tickets_user, upsert_target,
                user_delete, user_get, user_set_permissions, user_set_role,
                user_upsert_request, users_list)
from narxoz import (ApiError, Auth, all_subjects, cache_clear, drop_user_auth,
                    drop_subject, fetch_add_drop_catalog, fetch_streams, get_auth_for,
                    safe_swap_stream, schedule_slots, unselect)
from notify import (admin_approve, admin_block, admin_preapprove, admin_set_perm,
                    admin_set_role, broadcast, maybe_auto_approve, notify_new_request,
                    notify_new_ticket, notify_ticket_reply, notify_user,
                    preapproved_list, preapproved_remove, tg_send_document)
from metrics import record_request, request_stats, server_metrics
from services import (FEATURES, _slot_minutes, _throttle_hit, api_my, api_plan,
                      api_streams, conflict_names, feats_get, feats_set, get_user_permissions,
                      get_user_role, has_permission, nns_enabled, nns_set, remind_enabled,
                      remind_set, user_busy, verify_init_data)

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
        if p.startswith("/api/"):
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
                return {
                    "tg_id": int(config.OWNER_ID),
                    "user": {"id": int(config.OWNER_ID), "first_name": name},
                    "status": "approved",
                    "role": "owner",
                    "admin": True
                }
            return None
        tg_id = user.get("id")
        self._tg = tg_id
        self._name = user.get("first_name") or user.get("username") or ""
        is_owner = config.OWNER_ID and str(tg_id) == str(config.OWNER_ID)
        rec = None if is_owner else user_get(tg_id)
        status = "approved" if is_owner else (rec["status"] if rec else "none")
        role = "owner" if is_owner else (rec.get("role") or "student" if rec else "restricted")
        is_admin = bool(is_owner or role in ("owner", "admin"))
        return {
            "tg_id": tg_id,
            "user": user,
            "status": status,
            "role": role,
            "admin": is_admin
        }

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
        tg_id = ctx["tg_id"]

        try:
            if u.path == "/api/me":
                sys_mode = setting_get("system_mode", "registration")
                perms = get_user_permissions(tg_id)
                out = {
                    "status": ctx["status"],
                    "role": ctx["role"],
                    "admin": ctx["admin"],
                    "tg_id": tg_id,
                    "name": ctx["user"].get("first_name"),
                    "permissions": perms,
                    "system_mode": sys_mode,
                    "notify_new_streams": nns_enabled(tg_id),
                    "remind": remind_enabled(tg_id),
                    "acad_start": setting_get("acad_start", ""),
                    "acad_end": setting_get("acad_end", ""),
                    "system_calendar_event_type_id": setting_get("system_calendar_event_type_id", SYSTEM_CALENDAR_EVENT_TYPE_ID),
                    "add_drop_event_type_id": setting_get("add_drop_event_type_id", ADD_DROP_EVENT_TYPE_ID),
                    "reg_closed": config.REG_CLOSED or (sys_mode == "calendar_only"),
                    "max_targets": perms.get("max_targets", 5),
                    "can_autoreg": perms.get("can_autoreg", True),
                    "can_add_drop": perms.get("can_add_drop", True),
                }
                if ctx["admin"]:
                    out["max_users"] = int(setting_get("max_users", MAX_USERS_DEFAULT))
                    out["approved"] = count_approved()
                return self._send(200, out)

            if u.path == "/api/notifications":
                page = max(1, int(q.get("page", ["1"])[0]))
                limit = min(50, max(5, int(q.get("limit", ["15"])[0])))
                offset = (page - 1) * limit
                items, total = notifications_user(tg_id, limit=limit, offset=offset)
                return self._send(200, {
                    "notifications": items,
                    "total": total,
                    "page": page,
                    "pages": math.ceil(total / limit) if total else 1
                })

            if u.path == "/api/support/tickets":
                is_app = bool(ctx["admin"] or (ctx["status"] == "approved"))
                cnt = ticket_count(tg_id)
                page = max(1, int(q.get("page", ["1"])[0]))
                limit = min(50, max(5, int(q.get("limit", ["15"])[0])))
                offset = (page - 1) * limit
                items = tickets_user(tg_id, limit=limit, offset=offset)
                res = {
                    "tickets": items,
                    "attempts": cnt,
                    "max_attempts": None if is_app else 3,
                    "can_send": bool(is_app or cnt < 3),
                    "status": ctx["status"],
                    "total": cnt,
                    "page": page,
                    "pages": math.ceil(cnt / limit) if cnt else 1
                }
                if ctx["admin"]:
                    adm_st = q.get("status", [None])[0]
                    adm_items, adm_total = paginated_tickets(limit=limit, offset=offset, status=adm_st)
                    res["all_tickets"] = adm_items
                    res["all_total"] = adm_total
                    res["open_count"] = ticket_open_count()
                    res["admin_pages"] = math.ceil(adm_total / limit) if adm_total else 1
                return self._send(200, res)

            # ---- admin-only endpoints ----
            if u.path == "/api/admin/users":
                if not ctx["admin"]:
                    return self._send(403, {"error": "forbidden"})
                page = max(1, int(q.get("page", ["1"])[0]))
                limit = min(100, max(5, int(q.get("limit", ["15"])[0])))
                offset = (page - 1) * limit
                u_st = q.get("status", [None])[0]
                u_role = q.get("role", [None])[0]
                search = q.get("search", [""])[0]
                users, total = paginated_users(limit=limit, offset=offset, status=u_st, role=u_role, search=search)
                users_with_feats = [dict(u, features=feats_get(u["tg_id"]), permissions=get_user_permissions(u["tg_id"])) for u in users]
                return self._send(200, {
                    "users": users_with_feats,
                    "total": total,
                    "page": page,
                    "pages": math.ceil(total / limit) if total else 1,
                    "max_users": int(setting_get("max_users", MAX_USERS_DEFAULT)),
                    "approved": count_approved(),
                    "preapproved": preapproved_list(),
                    "roles": ROLES,
                    "feature_names": FEATURES,
                    "features_global": feats_get(),
                    "features_me": feats_get(config.OWNER_ID)
                })

            if u.path == "/api/admin/metrics":
                if not ctx["admin"]:
                    return self._send(403, {"error": "forbidden"})
                return self._send(200, {
                    "server": server_metrics(),
                    "requests": request_stats(),
                    "uptime": fmt_dur(time.time() - STATE["start_time"]),
                    "checks": STATE["checks"]
                })

            if u.path == "/api/admin/audit":
                if not ctx["admin"]:
                    return self._send(403, {"error": "forbidden"})
                page = max(1, int(q.get("page", ["1"])[0]))
                limit = min(100, max(5, int(q.get("limit", ["20"])[0])))
                offset = (page - 1) * limit
                act = q.get("action", [None])[0]
                uid = q.get("tg_id", [None])[0]
                logs, total = audit_logs_list(limit=limit, offset=offset, action=act, tg_id=int(uid) if uid else None)
                return self._send(200, {
                    "logs": logs,
                    "total": total,
                    "page": page,
                    "pages": math.ceil(total / limit) if total else 1
                })

            if u.path == "/api/admin/logs":
                if not ctx["admin"]:
                    return self._send(403, {"error": "forbidden"})
                lvl = q.get("level", [""])[0].upper()
                search = q.get("search", [""])[0].lower()
                page = max(1, int(q.get("page", ["1"])[0]))
                limit = min(100, max(5, int(q.get("limit", ["25"])[0])))

                items = list(config.RECENT_LOGS)
                if not items:
                    log_file = config.LOG_DIR / "auto_bot.log"
                    if log_file.exists():
                        try:
                            lines = log_file.read_text(encoding="utf-8", errors="ignore").splitlines()[-400:]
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
                if search:
                    items = [x for x in items if search in (x.get("msg", "")).lower()]
                items.reverse()
                total = len(items)
                offset = (page - 1) * limit
                page_items = items[offset:offset + limit]
                return self._send(200, {
                    "logs": page_items,
                    "total": total,
                    "page": page,
                    "pages": math.ceil(total / limit) if total else 1
                })

            # --- дальше нужен approved + рабочий auth ---
            if ctx["status"] != "approved":
                return self._send(403, {"error": "not_approved", "status": ctx["status"]})
            auth = get_auth_for(ctx["tg_id"])
            if not auth:
                return self._send(403, {"error": "not_approved", "status": ctx["status"]})

            if u.path == "/api/subjects":
                page = max(1, int(q.get("page", ["1"])[0]))
                limit = int(q.get("limit", ["0"])[0])
                search = q.get("search", [""])[0].strip().lower()
                st_filter = q.get("filter", ["all"])[0]

                subjs = all_subjects(auth)
                if search:
                    subjs = [s for s in subjs if search in (s.get("name") or "").lower()]
                if st_filter == "registered":
                    subjs = [s for s in subjs if s.get("current_stream_id")]
                elif st_filter == "unregistered":
                    subjs = [s for s in subjs if not s.get("current_stream_id")]

                total = len(subjs)
                if limit > 0:
                    offset = (page - 1) * limit
                    page_items = subjs[offset:offset + limit]
                else:
                    page_items = subjs
                return self._send(200, {
                    "subjects": page_items,
                    "total": total,
                    "page": page,
                    "pages": math.ceil(total / limit) if limit > 0 and total else 1
                })

            if u.path == "/api/streams":
                return self._send(200, {"streams": api_streams(auth, q)})

            if u.path == "/api/my":
                return self._send(200, {"items": api_my(auth)})

            if u.path == "/api/add-drop/catalog":
                cid = q.get("curriculum_id", [""])[0]
                return self._send(200, {"catalog": fetch_add_drop_catalog(auth, cid) if cid else all_subjects(auth)})

            if u.path == "/api/plan":
                return self._send(200, api_plan(auth, q.get("profile", ["study"])[0],
                                                q.get("when", ["morning"])[0],
                                                q.get("teacher", [""])[0][:60],
                                                q.get("avoid_days", [""])[0][:60]))

            if u.path == "/api/targets":
                page = max(1, int(q.get("page", ["1"])[0]))
                limit = int(q.get("limit", ["0"])[0])
                f_mode = q.get("filter", ["all"])[0]
                if limit > 0:
                    offset = (page - 1) * limit
                    items, total = paginated_targets(tg_id, limit=limit, offset=offset, filter_mode=f_mode)
                else:
                    items = load_targets(tg_id)
                    total = len(items)
                return self._send(200, {
                    "targets": items,
                    "total": total,
                    "page": page,
                    "pages": math.ceil(total / limit) if limit > 0 and total else 1,
                    "status": STATE["target_status"],
                    "prefix": f"{ctx['tg_id']}:"
                })

        except ApiError as e:
            if e.status in (400, 401, 403, 404):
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
                if _throttle_hit(tg_id, 6):
                    return self._send(429, {"error": "too_many"})
                try:
                    Auth(nu, np, uid=str(tg_id)).login()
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

            # ---- admin endpoints ----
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
                if u.path == "/api/admin/user/role":
                    target_id = body.get("tg_id")
                    new_role = body.get("role")
                    ok, msg = admin_set_role(target_id, new_role)
                    return self._send(200, {"ok": ok, "message": msg})
                if u.path == "/api/admin/user/permissions":
                    target_id = body.get("tg_id")
                    perms = body.get("permissions") or {}
                    user_set_permissions(target_id, perms)
                    drop_user_auth(target_id)
                    return self._send(200, {"ok": True})
                if u.path == "/api/admin/setmax":
                    setting_set("max_users", int(body["max_users"]))
                    return self._send(200, {"ok": True})
                if u.path == "/api/admin/broadcast":
                    text = (body.get("text") or "").strip()
                    role_filter = body.get("role")
                    n = broadcast(text, role_filter=role_filter)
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
                    target = body.get("tg_id")
                    return self._send(200, {"ok": True,
                        "features": feats_set(int(target) if target else None,
                                              body.get("features") or {})})
                if u.path == "/api/admin/settings":
                    if "system_mode" in body:
                        sm = str(body["system_mode"]).strip().lower()
                        setting_set("system_mode", sm)
                        config.REG_CLOSED = (sm == "calendar_only")
                        setting_set("reg_closed", "1" if config.REG_CLOSED else "0")
                        cache_clear()
                    if "system_calendar_event_type_id" in body:
                        setting_set("system_calendar_event_type_id", str(body["system_calendar_event_type_id"]).strip())
                    if "add_drop_event_type_id" in body:
                        setting_set("add_drop_event_type_id", str(body["add_drop_event_type_id"]).strip())
                    if "max_users" in body:
                        setting_set("max_users", int(body["max_users"]))
                    return self._send(200, {"ok": True})
                if u.path == "/api/admin/regmode":
                    config.REG_CLOSED = bool(body.get("closed"))
                    setting_set("reg_closed", "1" if config.REG_CLOSED else "0")
                    cache_clear()
                    return self._send(200, {"ok": True, "closed": config.REG_CLOSED})
                if u.path == "/api/admin/calendar":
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

            if config.REG_CLOSED and u.path in ("/api/register", "/api/unselect", "/api/targets", "/api/add-drop/swap", "/api/add-drop/drop"):
                return self._send(403, {"error": "reg_closed"})

            # Safe Swap / Register
            if u.path in ("/api/register", "/api/add-drop/swap"):
                if not has_permission(tg_id, "can_add_drop" if "add-drop" in u.path else "can_autoreg"):
                    return self._send(403, {"error": "permission_denied"})

                # Проверка расписания на конфликт ДО любых действий
                if body.get("subject_id"):
                    ts = {"curriculum_id": body["curriculum_id"], "subject_id": body["subject_id"],
                          "study_years_id": body.get("study_years_id"),
                          "period": body.get("period", 1)}
                    cand = next((x for x in fetch_streams(auth, ts)
                                 if x.get("id") == body["stream_id"]), None)
                    conf = conflict_names(_slot_minutes(schedule_slots(cand)) if cand else [],
                                          user_busy(auth, body["subject_id"]))
                    if conf:
                        return self._send(200, {
                            "ok": False,
                            "conflict": True,
                            "message": "Конфликт по времени с: " + ", ".join(conf) + ". Сначала освободите это время."
                        })

                uname = ctx["user"].get("first_name") or ctx["user"].get("username") or ""
                ok, message, status_code, act_id = safe_swap_stream(
                    auth=auth,
                    icsid=body["icsid"],
                    curriculum_id=body["curriculum_id"],
                    new_id=body["stream_id"],
                    old_id=body.get("old_stream_id"),
                    label=body.get("label") or body["stream_id"],
                    tg_id=tg_id,
                    user_name=uname
                )
                notify_user(tg_id, ("✅ " if ok else ("🛡 " if status_code == "rollback_ok" else "⚠️ ")) + message)
                return self._send(200, {"ok": ok, "message": message, "status_code": status_code, "actual_stream_id": act_id})

            if u.path in ("/api/unselect", "/api/add-drop/drop"):
                uname = ctx["user"].get("first_name") or ctx["user"].get("username") or ""
                ok, msg = drop_subject(auth, body["icsid"], curriculum_id=body.get("curriculum_id"), tg_id=tg_id, user_name=uname)
                notify_user(tg_id, "🗑 Запись на дисциплину отменена.")
                return self._send(200, {"ok": ok, "message": msg})

            if u.path in ("/api/targets", "/api/targets/update"):
                if not has_permission(tg_id, "can_watch"):
                    return self._send(403, {"error": "watch_permission_denied"})
                perms = get_user_permissions(tg_id)
                max_t = perms.get("max_targets", 5)
                cur_targets = load_targets(tg_id)
                tid = body.get("id") or uuid.uuid4().hex[:8]
                existing = any(t.get("id") == tid for t in cur_targets)
                if not existing and len(cur_targets) >= max_t:
                    return self._send(400, {"error": "limit_exceeded", "message": f"Достигнут лимит активных целей ({max_t}). Улучшите роль или удалите старые цели."})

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
            if e.status in (400, 401, 403, 404):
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
