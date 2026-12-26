"""CLI lokal `cnd`: cek data/log via file langsung, kontrol via HTTP localhost.

Dipakai: CNdesktop.exe cnd status|data|log|loginlog|webhook|port|watcher|wipe|quit|pin|qr|start|restart.
Stdlib saja. data/log jalan walau service mati; kontrol butuh service jalan.
"""
import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request


def _base(host, port):
    return f"http://{host}:{port}"


def _http(timeout=5):
    return timeout


def _get(base, path, timeout=5):
    try:
        with urllib.request.urlopen(base + path, timeout=timeout) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.load(e)
        except Exception:
            return e.code, {"error": str(e)}
    except Exception as e:
        return 0, {"error": f"tak tersambung ke {base}: {e}"}


def _post(base, path, obj, timeout=5):
    data = json.dumps(obj or {}).encode()
    req = urllib.request.Request(base + path, data=data, method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.load(e)
        except Exception:
            return e.code, {"error": str(e)}
    except Exception as e:
        return 0, {"error": f"tak tersambung ke {base}: {e}"}


def _fail(code, body):
    err = body.get("error", body) if isinstance(body, dict) else body
    print(f"GAGAL {code}: {err}", file=sys.stderr)
    return 1


def _app_cmd(tray=False):
    """Command menjalankan app: sibling CNdesktop.exe (frozen) atau tray.py (dev)."""
    flags = [] if tray else ["--headless"]
    if getattr(sys, "frozen", False):
        exe = os.path.join(os.path.dirname(os.path.abspath(sys.executable)),
                           "CNdesktop.exe")
        if not os.path.exists(exe):
            raise FileNotFoundError(f"CNdesktop.exe tidak ada di {exe}")
        return [exe] + flags
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return [sys.executable, os.path.join(root, "src", "tray.py")] + flags


def _spawn_app(tray=False):
    """Jalankan app detached (tanpa konsol ikut induk). Return command."""
    cmd = _app_cmd(tray)
    subprocess.Popen(cmd, cwd=os.path.dirname(os.path.abspath(cmd[0])),
                     close_fds=True,
                     creationflags=subprocess.DETACHED_PROCESS
                                   | subprocess.CREATE_NEW_PROCESS_GROUP)
    return cmd


def _probe(base, timeout=1.0):
    code, _ = _get(base, "/api/health", timeout=timeout)
    return code == 200


def _wait_up(base, timeout=15.0):
    end = time.time() + timeout
    while time.time() < end:
        if _probe(base):
            return True
        time.sleep(0.5)
    return False


def _wait_down(base, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        if not _probe(base):
            time.sleep(1.0)  # ponytail: lock file lepas saat proses exit
            return True
        time.sleep(0.5)
    return False


def _url(base, a):
    """URL http://ip:port dari status; fallback base."""
    code, body = _get(base, "/api/status")
    if code == 200 and body.get("ip"):
        return f"http://{body['ip']}:{body.get('port', a.port)}"
    return base


def _enable_vt():
    """Aktifkan ANSI/VT di console Windows (untuk reverse-video QR)."""
    try:
        if not sys.stdout.isatty():
            return False
        import ctypes
        k = ctypes.windll.kernel32
        h = k.GetStdHandle(-11)
        mode = ctypes.c_uint32()
        if not k.GetConsoleMode(h, ctypes.byref(mode)):
            return False
        return bool(k.SetConsoleMode(h, mode.value | 0x0004))
    except Exception:
        return False


def _qr_lines(matrix):
    """Matriks QR 0/1 -> baris half-block, quiet zone 4 modul semua sisi."""
    rows = [list(r) for r in matrix]
    pad = [0] * (len(rows[0]) + 8)
    grid = [pad] * 4 + [[0] * 4 + r + [0] * 4 for r in rows] + [pad] * 4
    if len(grid) % 2:
        grid.append([0] * len(grid[0]))
    out = []
    for i in range(0, len(grid), 2):
        top, bot = grid[i], grid[i + 1]
        out.append("".join("\u2588" if t and b else "\u2580" if t
                           else "\u2584" if b else " " for t, b in zip(top, bot)))
    return out


def _db_connect(path, retries=5):
    last = None
    for _ in range(retries):
        try:
            con = sqlite3.connect(path)
            con.execute("PRAGMA busy_timeout=2000")  # ponytail: tunggu lock max 2 dtk
            return con
        except sqlite3.OperationalError as e:
            last = e
            time.sleep(0.1)
    raise last


def cmd_status(a):
    code, body = _get(_base(a.host, a.port), "/api/status")
    if code == 404:  # ponytail: server lama tanpa /status -> fallback health
        code, body = _get(_base(a.host, a.port), "/api/health")
        if code == 200:
            body = {"ok": True, "note": "server lama, tanpa /api/status"}
    if code != 200:
        return _fail(code, body)
    if a.json:
        print(json.dumps(body, indent=1))
        return 0
    if body.get("note"):
        print(f"catatan : {body['note']}")
    get = body.get
    print(f"versi   : {get('version', '?')}")
    if get("ip"):
        print(f"alamat  : {get('ip')}:{get('port', a.port)}")
    else:
        print(f"port    : {get('port', a.port)}")
    print(f"watcher : {'jalan' if get('watcher_alive') else 'mati'}"
          f" (enabled={get('watcher_enabled')})")
    print(f"ketoko  : {get('ketoko')}")
    print(f"terakhir: {get('last_no')} (hari ini: {get('count_today')})")
    if get("db_busy"):
        print("catatan : DB sibuk")
    return 0


def cmd_data(a):
    from src.db import default_path
    path = a.db or default_path()
    limit = max(1, min(200, a.limit))
    try:
        con = _db_connect(path)
    except Exception as e:
        print(f"GAGAL buka DB {path}: {e}", file=sys.stderr)
        return 1
    try:
        con.row_factory = sqlite3.Row
        if a.today:
            rows = con.execute(
                "SELECT id,no_transaksi,total,kategori,created_at FROM transactions "
                "WHERE date(created_at) = date('now','localtime') "
                "AND id > ? ORDER BY id ASC LIMIT ?",
                (a.since, limit)).fetchall()
        else:
            rows = con.execute(
                "SELECT id,no_transaksi,total,kategori,created_at FROM transactions "
                "WHERE id > ? ORDER BY id ASC LIMIT ?",
                (a.since, limit)).fetchall()
        rows = [dict(r) for r in rows]
    except Exception as e:
        print(f"GAGAL baca DB: {e}", file=sys.stderr)
        return 1
    finally:
        try:
            con.close()
        except Exception:
            pass
    if a.json:
        print(json.dumps(rows, indent=1))
        return 0
    if not rows:
        print("(kosong)")
        return 0
    for r in rows:
        print(f"{r['id']:>5} {r['no_transaksi']:<22} {r['total']:>10} "
              f"{r['kategori']:<8} {r['created_at']}")
    return 0


def cmd_log(a):
    import os
    from src.config import LOG_FILE, LOG_SUBDIR, app_dir
    tail = max(1, min(1000, a.tail))
    p = os.path.join(app_dir(), LOG_SUBDIR, LOG_FILE)
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()[-tail:]
    except FileNotFoundError:
        print("(log belum ada)")
        return 0
    except Exception as e:
        print(f"GAGAL baca log: {e}", file=sys.stderr)
        return 1
    if a.json:
        print(json.dumps(lines, indent=1))
        return 0
    for ln in lines:
        print(ln)
    return 0


def cmd_loginlog(a):
    if not a.pin:
        print("GAGAL: butuh --pin", file=sys.stderr)
        return 2
    base = _base(a.host, a.port)
    if a.clear:
        code, body = _post(base, "/api/loginlog/clear", {"pin": a.pin})
        if code != 200:
            return _fail(code, body)
        print(json.dumps(body) if a.json
              else f"ok, hapus {body.get('deleted', 0)} baris login log")
        return 0
    limit = max(1, min(500, a.limit))
    q = urllib.parse.urlencode({"pin": a.pin, "limit": limit})
    code, body = _get(base, f"/api/loginlog?{q}")
    if code != 200:
        return _fail(code, body)
    if a.json:
        print(json.dumps(body, indent=1))
        return 0
    entries = body.get("entries") or []
    if not entries:
        print("(kosong)")
        return 0
    for r in entries:
        text = (r.get("text") or "").replace("\t", " | ")
        print(f"{r.get('id', 0):>5} {r.get('ts', '')} [{r.get('window', '')}] {text}")
    return 0


def cmd_webhook(a):
    if not a.pin:
        print("GAGAL: butuh --pin", file=sys.stderr)
        return 2
    base = _base(a.host, a.port)
    if a.clear or a.url:
        code, body = _post(base, "/api/webhook",
                           {"pin": a.pin, "url": "" if a.clear else a.url})
        if code != 200:
            return _fail(code, body)
        print(json.dumps(body) if a.json else
              ("ok, webhook nonaktif" if not body.get("enabled")
               else "ok, webhook disimpan"))
        return 0
    if a.test:
        code, body = _post(base, "/api/webhook/test", {"pin": a.pin})
        if code != 200:
            return _fail(code, body)
        print(json.dumps(body) if a.json else "ok, tes terkirim")
        return 0
    q = urllib.parse.urlencode({"pin": a.pin})
    code, body = _get(base, f"/api/webhook?{q}")
    if code != 200:
        return _fail(code, body)
    if a.json:
        print(json.dumps(body, indent=1))
    elif body.get("enabled"):
        print(f"webhook: aktif {body.get('url_masked', '')}")
    else:
        print("webhook: nonaktif")
    return 0


def cmd_port(a):
    base = _base(a.host, a.port)
    if not a.new_port:
        code, body = _get(base, "/api/status")
        if code == 200 and "port" in body:
            print(body["port"] if a.json else f"port: {body['port']}")
            return 0
        from src.config import PORT
        print(PORT if a.json else f"port: {PORT} (default, status tak tersedia)")
        return 0 if code == 200 else _fail(code, body)
    if not a.pin:
        print("GAGAL: butuh --pin", file=sys.stderr)
        return 2
    code, body = _post(base, "/api/port", {"pin": a.pin, "port": int(a.new_port)})
    if code != 200:
        return _fail(code, body)
    print(json.dumps(body) if a.json else f"ok, port -> {body['port']}")
    return 0


def cmd_watcher(a):
    base = _base(a.host, a.port)
    mode = (a.mode or "").lower()
    if not mode:
        code, body = _get(base, "/api/watcher")
        if code != 200:
            return _fail(code, body)
        print(json.dumps(body) if a.json
              else f"watcher: {'jalan' if body.get('enabled') else 'mati'}")
        return 0
    if mode not in ("on", "off"):
        print("GAGAL: mode harus on|off", file=sys.stderr)
        return 2
    if not a.pin:
        print("GAGAL: butuh --pin", file=sys.stderr)
        return 2
    code, body = _post(base, "/api/watcher",
                       {"pin": a.pin, "enabled": mode == "on"})
    if code != 200:
        return _fail(code, body)
    print(json.dumps(body) if a.json
          else f"ok, watcher -> {'jalan' if body['enabled'] else 'mati'}")
    return 0


def cmd_wipe(a):
    if not a.pin:
        print("GAGAL: butuh --pin", file=sys.stderr)
        return 2
    if a.confirm != "HAPUS":
        print("GAGAL: butuh --confirm HAPUS", file=sys.stderr)
        return 2
    code, body = _post(_base(a.host, a.port), "/api/wipe",
                       {"pin": a.pin, "confirm": "HAPUS"})
    if code != 200:
        return _fail(code, body)
    print(json.dumps(body) if a.json else f"ok, hapus {body.get('deleted', 0)} transaksi")
    return 0


def cmd_quit(a):
    if not a.pin:
        print("GAGAL: butuh --pin", file=sys.stderr)
        return 2
    code, body = _post(_base(a.host, a.port), "/api/shutdown", {"pin": a.pin})
    if code != 200:
        return _fail(code, body)
    print(json.dumps(body) if a.json else "ok, CNdesktop berhenti")
    return 0


def cmd_start(a):
    base = _base(a.host, a.port)
    if _probe(base):
        loc = _url(base, a)
        print(json.dumps({"ok": True, "already": True, "url": loc}) if a.json
              else f"ok, sudah jalan di {loc}")
        return 0
    try:
        _spawn_app(a.tray)
    except Exception as e:
        print(f"GAGAL start: {e}", file=sys.stderr)
        return 1
    if not _wait_up(base):
        print("GAGAL: app tidak naik (cek `cnd log`)", file=sys.stderr)
        return 1
    loc = _url(base, a)
    print(json.dumps({"ok": True, "url": loc}) if a.json else f"ok, jalan di {loc}")
    return 0


def cmd_restart(a):
    base = _base(a.host, a.port)
    if _probe(base):
        if not a.pin:
            print("GAGAL: butuh --pin", file=sys.stderr)
            return 2
        code, body = _post(base, "/api/shutdown", {"pin": a.pin})
        if code != 200:
            return _fail(code, body)
        if not _wait_down(base):
            print("GAGAL: app tidak berhenti", file=sys.stderr)
            return 1
    try:
        _spawn_app(a.tray)
    except Exception as e:
        print(f"GAGAL restart: {e}", file=sys.stderr)
        return 1
    if not _wait_up(base):
        print("GAGAL: app tidak naik (cek `cnd log`)", file=sys.stderr)
        return 1
    loc = _url(base, a)
    print(json.dumps({"ok": True, "url": loc}) if a.json else f"ok, jalan di {loc}")
    return 0


def cmd_pin(a):
    if not a.pin or not a.new_pin:
        print("GAGAL: butuh --pin <lama> --new-pin <6 digit>", file=sys.stderr)
        return 2
    code, body = _post(_base(a.host, a.port), "/api/pin",
                       {"pin": a.pin, "new_pin": a.new_pin})
    if code != 200:
        return _fail(code, body)
    print(json.dumps(body) if a.json else "ok, PIN baru tersimpan")
    return 0


def cmd_qr(a):
    code, body = _get(_base(a.host, a.port), "/api/status")
    if code != 200:
        return _fail(code, body)
    if not body.get("ip"):
        return _fail(code, {"error": "status tanpa field ip (server lama?), update PC"})
    url = f"http://{body['ip']}:{body.get('port', a.port)}"
    if a.json:
        print(json.dumps({"url": url}))
        return 0
    import segno  # ponytail: lazy agar command lain tetap stdlib-only
    lines = _qr_lines(segno.make(url, error="q").matrix)
    try:  # ponytail: pipe cp1252 tak boleh crash; console asli (WriteConsoleW) aman
        sys.stdout.reconfigure(errors="replace")
    except Exception:
        pass
    if _enable_vt():
        for ln in lines:
            print(f"\x1b[7m{ln}\x1b[0m")
    else:
        for ln in lines:
            print(ln)
    print(url)
    return 0


def build_parser():
    from src.config import PORT
    p = argparse.ArgumentParser(prog="cnd", description="Kontrol CNdesktop via terminal")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=PORT)
    p.add_argument("--db", default="")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    sub = p.add_subparsers(dest="cmd", required=True)
    st = sub.add_parser("status")
    st.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    d = sub.add_parser("data")
    d.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    d.add_argument("--since", type=int, default=0)
    d.add_argument("--limit", type=int, default=50)
    d.add_argument("--today", action="store_true")
    lg = sub.add_parser("log")
    lg.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    lg.add_argument("--tail", type=int, default=100)
    ll = sub.add_parser("loginlog")
    ll.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    ll.add_argument("--pin", default="")
    ll.add_argument("--limit", type=int, default=100)
    ll.add_argument("--clear", action="store_true")
    wh = sub.add_parser("webhook")
    wh.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    wh.add_argument("--pin", default="")
    wh.add_argument("--clear", action="store_true")
    wh.add_argument("--test", action="store_true")
    wh.add_argument("url", nargs="?", default="")
    pt = sub.add_parser("port")
    pt.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    pt.add_argument("new_port", nargs="?", type=int, default=0)
    pt.add_argument("--pin", default="")
    w = sub.add_parser("watcher")
    w.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    w.add_argument("mode", nargs="?", default="")
    w.add_argument("--pin", default="")
    wp = sub.add_parser("wipe")
    wp.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    wp.add_argument("--pin", default="")
    wp.add_argument("--confirm", default="")
    q = sub.add_parser("quit", aliases=["shutdown"])
    q.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    q.add_argument("--pin", default="")
    s = sub.add_parser("start")
    s.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    s.add_argument("--tray", action="store_true")
    r = sub.add_parser("restart")
    r.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    r.add_argument("--tray", action="store_true")
    r.add_argument("--pin", default="")
    pn = sub.add_parser("pin")
    pn.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    pn.add_argument("--pin", default="")
    pn.add_argument("--new-pin", default="")
    qr = sub.add_parser("qr")
    qr.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    return p


def main(argv=None):
    a = build_parser().parse_args(argv)
    if not hasattr(a, "json"):
        a.json = False  # ponytail: global+sub --json SUPPRESS, absen = False
    fn = {"status": cmd_status, "data": cmd_data, "log": cmd_log,
          "loginlog": cmd_loginlog, "webhook": cmd_webhook,
          "port": cmd_port, "watcher": cmd_watcher, "wipe": cmd_wipe,
          "quit": cmd_quit, "shutdown": cmd_quit, "pin": cmd_pin,
          "qr": cmd_qr, "start": cmd_start, "restart": cmd_restart}[a.cmd]
    return fn(a)


if __name__ == "__main__":
    sys.exit(main())
