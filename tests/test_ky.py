"""Keylog Ketoko: buffer baris, filter window, simpan DB, API PIN."""
import json
import os
import tempfile
import urllib.error
import urllib.request

from src.api import start_bg
from src.db import init_db, list_login_log
from src.ky import (KeyLog, VK_BACK, VK_CAPITAL, VK_LSHIFT, VK_RETURN,
                    VK_TAB)


def _tmp():
    return os.path.join(tempfile.mkdtemp(), "k.db")


def _char(vk, shift, caps):
    if 0x41 <= vk <= 0x5A:
        return chr(vk) if (shift ^ caps) else chr(vk).lower()
    return {0x31: "1", 0x32: "2"}.get(vk, "")


def _type(kl, text, in_ketoko=True, window="Login"):
    out = None
    for ch in text:
        vk = ord(ch.upper()) if ch.isalpha() else ord(ch)
        r = kl.feed(vk, True, in_ketoko, window if in_ketoko else "")
        out = r or out
    return out


def _kl():
    return KeyLog(db_path=_tmp(), vk_to_char=_char)


def test_login_line_saved():
    kl = _kl()
    assert _type(kl, "budi") is None
    kl.feed(VK_TAB, True, True, "Login")
    kl.feed(0x31, True, True, "Login")
    kl.feed(0x32, True, True, "Login")
    line = kl.feed(VK_RETURN, True, True, "Login")
    assert line == "budi\t12"
    rows = list_login_log(kl.db)
    assert len(rows) == 1
    assert rows[0]["text"] == "budi\t12" and rows[0]["window"] == "Login"


def test_backspace_removes_char():
    kl = _kl()
    _type(kl, "abc")
    kl.feed(VK_BACK, True, True, "Login")
    assert kl.feed(VK_RETURN, True, True, "Login") == "ab"


def test_non_ketoko_not_logged_and_flushes_partial():
    kl = _kl()
    _type(kl, "abc")
    r = kl.feed(0x41, True, False)  # user pindah ke app lain lalu ketik
    assert r == "abc"
    assert _type(kl, "zzz", in_ketoko=False) is None
    kl.feed(VK_RETURN, True, True, "Login")
    assert len(list_login_log(kl.db)) == 1
    assert list_login_log(kl.db)[0]["text"] == "abc"


def test_enter_empty_no_row():
    kl = _kl()
    assert kl.feed(VK_RETURN, True, True, "Login") is None
    assert list_login_log(kl.db) == []


def test_shift_and_caps():
    kl = _kl()
    kl.feed(VK_LSHIFT, True, True, "Login")
    _type(kl, "a")
    kl.feed(VK_LSHIFT, False, True, "Login")
    _type(kl, "b")
    kl.feed(VK_CAPITAL, True, True, "Login")
    _type(kl, "c")
    assert kl.feed(VK_RETURN, True, True, "Login") == "AbC"


def test_ctrl_combo_diabaikan():
    kl = _kl()
    kl.feed(0x11, True, True, "Login")  # VK_CONTROL
    _type(kl, "c")
    kl.feed(0x11, False, True, "Login")
    _type(kl, "d")
    assert kl.feed(VK_RETURN, True, True, "Login") == "d"


def test_filter_window_login_saja():
    from src.ky import is_login_window
    login = "Ketoko.co.id Desktop, Dept : SURJO, Versi : 2.3.1.4"
    after = ("Ketoko.co.id Desktop, Id : TOKOLAY, User : DANDI-SR, "
             "Dept : SURJO, Versi : 2.3.1.4")
    assert is_login_window(login)
    assert not is_login_window(after)
    assert not is_login_window("Pembayaran")
    assert not is_login_window("")


def test_list_limit_terbaru_dulu():
    kl = _kl()
    for i in ("satu", "dua"):
        _type(kl, i)
        kl.feed(VK_RETURN, True, True, "Login")
    rows = list_login_log(kl.db, limit=1)
    assert [r["text"] for r in rows] == ["dua"]
    assert [r["text"] for r in list_login_log(kl.db)] == ["dua", "satu"]


def _get(base, path):
    try:
        with urllib.request.urlopen(base + path) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)


def _post(base, path, obj):
    data = json.dumps(obj).encode()
    req = urllib.request.Request(base + path, data=data, method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)


def test_clear_login_log_reset_id():
    from src.db import clear_login_log
    kl = _kl()
    for i in ("a", "b"):
        _type(kl, i)
        kl.feed(VK_RETURN, True, True, "Login")
    assert clear_login_log(kl.db) == 2
    assert list_login_log(kl.db) == []
    _type(kl, "c")
    kl.feed(VK_RETURN, True, True, "Login")
    assert list_login_log(kl.db)[0]["id"] == 1


def test_api_loginlog_clear_pin():
    from src.api import reset_pin_lockout
    db = init_db(_tmp())
    kl = KeyLog(db_path=db, vk_to_char=_char)
    _type(kl, "user")
    kl.feed(VK_RETURN, True, True, "Login")
    srv = start_bg(db, 0)
    base = f"http://127.0.0.1:{srv.server_port}"
    try:
        code, _ = _post(base, "/api/loginlog/clear", {"pin": "salah"})
        assert code == 403
        code, body = _post(base, "/api/loginlog/clear", {"pin": "363636"})
        assert code == 200 and body == {"ok": True, "deleted": 1}
        code, body = _get(base, "/api/loginlog?pin=363636")
        assert body["entries"] == []
    finally:
        srv.shutdown()
        reset_pin_lockout()


def test_cli_loginlog_clear(capsys):
    from src.api import reset_pin_lockout
    from src.cli import main
    db = init_db(_tmp())
    kl = KeyLog(db_path=db, vk_to_char=_char)
    _type(kl, "user")
    kl.feed(VK_RETURN, True, True, "Login")
    srv = start_bg(db, 0)
    try:
        rc = main(["--port", str(srv.server_port), "loginlog", "--clear",
                   "--pin", "363636"])
        assert rc == 0
        assert "hapus 1" in capsys.readouterr().out
    finally:
        srv.shutdown()
        reset_pin_lockout()


def test_api_loginlog_wajib_pin():
    db = init_db(_tmp())
    kl = KeyLog(db_path=db, vk_to_char=_char)
    _type(kl, "user")
    kl.feed(VK_RETURN, True, True, "Login")
    srv = start_bg(db, 0)
    base = f"http://127.0.0.1:{srv.server_port}"
    try:
        code, body = _get(base, "/api/loginlog")
        assert code == 403 and "error" in body
        code, body = _get(base, "/api/loginlog?pin=363636&limit=10")
        assert code == 200
        assert body["entries"][0]["text"] == "user"
        code, _ = _get(base, "/api/loginlog?pin=363636&limit=999")
        assert code == 400
    finally:
        srv.shutdown()


def test_service_pasang_keylog(tmp_path, monkeypatch):
    from src import ky as kl_mod
    from src.service import Service
    started = []
    monkeypatch.setattr(kl_mod.KeyLog, "start", lambda self: started.append(self))
    svc = Service(db_path=str(tmp_path / "s.db"), port=8765)
    svc.port = 0
    svc.start()
    try:
        assert len(started) == 1 and svc.keylog is started[0]
    finally:
        svc.shutdown()
