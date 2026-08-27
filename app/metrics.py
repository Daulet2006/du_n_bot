"""МЕТРИКИ: нагрузка сервера + статистика запросов (для админ-мониторинга)."""

import threading
import time
from collections import defaultdict, deque

from config import STATE, fmt_dur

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
